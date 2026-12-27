# AUDIT_AND_RECOMMENDATIONS.md — код-ревью SihaVPN (vpn-billing)

> Отчёт read-only аудита (Senior Tech Lead + Security Engineer).
> **Исходный код при анализе не изменялся** — все правки ниже приведены как
> рекомендательные сниппеты для последующего внедрения.
> Парный документ: [`SERVICE_MAP.md`](SERVICE_MAP.md).
>
> Приоритет секций (по важности): **1) Security → 2) Performance → 3) Refactoring.**
> Ссылки на код — в формате `путь:строка` (пути внутри `siha-billing/`, если не
> указано иное).

---

> **🔄 Обновление — Фаза 2 (глубокое погружение, кросс-валидация, самопроверка).**
> Проведён второй, более глубокий проход: авторизация/IDOR, состояния гонки,
> модель конкурентности, fail-режимы, скрытые зависимости (триггеры БД, фоновые
> задачи). Итоги: находки Фазы 1 подтверждены и уточнены; добавлены новые
> (**S11** — гонка N-HWID cap; **S12** — fail-open rate-limit; **P3–P5** —
> конкурентность/старт/телеметрия); одна переоценённая находка ослаблена
> (**S7**). Раздел самопроверки и проверки безопасности самих правок — в конце
> («Фаза 2 — кросс-валидация»).

> **🔬 Обновление — Фаза 3 (микроскопический / параноидальный аудит).**
> Третий проход: утечки ресурсов и файловых дескрипторов, поведение при
> сетевых обрывах, блокировки event loop, busy-loop реконнектов, unbounded
> очереди, атомарность записи конфигов и небезопасный парсинг. Результат —
> новая секция **«Phase 3: Low-Level & Extreme Edge Cases» (L1–L9)** с
> точными сценариями отказа. Уточнена находка P3 (потолок удержания
> lock-window посчитан по реальным таймаутам → L9).

> **✅ Обновление — Фаза 4 (внедрение).** Находки ниже ЧАСТИЧНО ИСПРАВЛЕНЫ в
> ветке `claude/tender-keller-bw1pz0`. Схема БД при этом **не менялась**
> (`scripts/migrate.py` не тронут) — `main` работает с той же базой без правок.
> Верификация: ruff + compileall + **903 теста** (881 базовых + 22 новых
> регресс-теста на сами фиксы).
>
> | Статус | Находки |
> |--------|---------|
> | ✅ Исправлено | **S1** (XFF), **S5** (`esc`), **S11** (гонка N-HWID), **P1** (bcrypt→threadpool), **P2** (лишний коннект `/sub`), **L1** (атомарная запись), **L2** (сохранение конфига), **L3** (backoff реконнекта), **L4** (живость pub/sub), **L5** (потолок `sub:ipq`), **L6** (`/metrics`), **L7** (рассылка) |
> | ⏳ Отложено | **S4** (срок admin-cookie — меняет формат токена, нужен dual-read), **P3/L9** (бюджет провижна — риск прервать на полпути), **S2/S3** (пиннинг TLS панелей / SSH host-key), **L8** (журнал → journald), **S6/S12/S7/S9/S10/S8**, **R1–R3** |
>
> **Важная самокоррекция при внедрении (L4):** рекомендация «просто добавить
> `socket_timeout` к pubsub-клиенту» оказалась НЕВЕРНОЙ в исходном виде. В
> redis-py 5.3 `read_response` возвращает `None` только при ЯВНОМ таймауте, а
> при `socket_timeout` — **бросает** `TimeoutError`; `listen()` же читает без
> явного таймаута. То есть наивный фикс давал бы реконнект на КАЖДОМ простое
> канала invalidate (он молчит часами) — хуже исходной проблемы. Реализовано
> иначе: `get_message(timeout=…)` + плановое пересоздание подписки +
> перечитывание конфига по mtime.

## Общая оценка

Кодовая база **зрелая и заметно security-conscious**. До перечисления проблем
честно зафиксирую сильные стороны — их не нужно «чинить»:

- **Секреты:** systemd-creds (шифрованные), стартовая валидация с hard-fail на
  пустых/коротких/placeholder-значениях (`core/config.py:867-953`), Fernet для
  паролей панелей at-rest.
- **Аутентификация:** bcrypt (cost=12), constant-time сравнения везде
  (логин, CSRF, admin, Platega-подпись), отсутствие user-enumeration в логине
  (одинаковый текст ошибки), корректная проверка Google JWT (RS256 + aud + iss),
  проверка подписи Telegram initData.
- **Anti-abuse:** rate-limit по IP+email с репутацией и penalty/reward, Turnstile/
  math-капча, антифрод (chargeback/HWID-блэклист, disposable-email ЧС).
- **Инъекции:** SQL — параметризован везде; сортировка/фильтры — через whitelist
  (`SORT_MAP`/`SORT_FIELDS`/`STATUS_MAP`), LIKE-спецсимволы экранируются. **Нет**
  `eval`/`exec`/`pickle.loads`/`yaml.load`/`shell=True`/`os.system`. SSH —
  forced-command least-privilege с whitelist глаголов.
- **Платежи:** сумма зачисления берётся из **нашей** записи (`payment_row["amount"]`),
  не из тела callback → подделка webhook не изменит сумму; идемпотентность под
  `FOR UPDATE` + advisory-локи (deadlock-safe).
- **Веб-безопасность:** CSP/HSTS/Permissions-Policy, CSRF double-submit (веб) +
  Origin-check (админка) + SameSite, разделение процессов web/admin.

### Сводка находок

| # | Область | Severity | Кратко | Локация |
|---|---------|----------|--------|---------|
| S1 | Security | 🔴 Высокий | Спуфинг `X-Forwarded-For` → обход IP-rate-limit | `core/utils.py:18` |
| S2 | Security | 🟠 Средний | `verify=False` для панелей → MITM крадёт пароли | `core/http_client.py:55` |
| S3 | Security | 🟠 Средний | SSH к нодам без проверки host-key | `core/config.py:141`, `core/node_ssh.py:162` |
| S4 | Security | 🟠 Средний | Admin-cookie без срока действия | `api/admin/_common.py:136-141` |
| S5 | Security | 🟠 Средний | Потенциальный stored-XSS в админ-дашборде | `frontend/static/admin_dashboard.js` |
| S6 | Security | 🟡 Низкий | `X-Admin-Tier` из заголовка (зависит от nginx) | `api/admin/_common.py:155-168` |
| S7 | Security | 🟡 Низкий | Webhook доверяет `status` без server-to-server проверки | `api/web.py:3740` |
| S8 | Security | 🟡 Низкий | Argument-injection в SSH-глаголах (за флагом) | `core/node_ssh.py:56` |
| S9 | Security | 🟡 Низкий | Логирование деталей сессии на INFO | `core/auth.py:116-136` |
| S10 | Security | 🟡 Низкий | Fernet pass-through тихо пишет plaintext | `core/crypto.py:60-97` |
| **S11** | Security | 🟠 Средний | **Гонка N-HWID cap (TOCTOU) → обход лимита шаринга** | `api/web.py:781-789` |
| **S12** | Security | 🟡 Низкий | Rate-limit fail-open при сбое Redis (auth) | `core/ratelimit.py:141-145` |
| ~~S7~~ | Security | ⚪ Инфо (↓) | Webhook доверяет `status` — риск переоценён, ослаблено | `api/web.py:3740` |
| P1 | Performance | 🟠 Средний | bcrypt блокирует event-loop (не в threadpool) | `core/auth.py:47`, `api/web.py:2636` |
| P2 | Performance | 🟡 Низкий | `/sub`: лишний DB-коннект на cache-miss | `api/web.py:1553,1586` |
| **P3** | Performance | 🟠 Средний | Долгая DB-tx + advisory-lock поверх xray-HTTP | `stores/device_service.py:289` |
| **P4** | Performance | 🟡 Низкий | Массовый `UPDATE devices` на каждом рестарте web | `api/web.py:97-100` |
| **P5** | Performance | 🟡 Низкий | Телеметрия-task на каждый `/sub` (вкл. cache-hit) | `api/web.py:703` |
| R1 | Refactoring | — | Гигантские файлы (SRP) — `web.py` 9604 стр. | `api/web.py` и др. |
| R2 | Refactoring | — | Мёртвый/legacy-код (точные локации ниже) | см. §3 |
| R3 | Refactoring | — | DRY: дублирование `verify=False`-клиента | `api/admin/servers.py:1099` |
| **L1** | Low-level | 🔴 Высокий | Неатомарная запись конфигов → частичное чтение залипает в кэше `/sub` | `stores/config_files.py:147` |
| **L2** | Low-level | 🟠 Средний | Битый JSON обнуляет ВСЕ бизнес-настройки (вместо сохранения старых) | `core/business_settings.py:78-89` |
| **L3** | Low-level | 🟠 Средний | Busy-loop реконнекта pub/sub при «чистом» выходе из `listen()` | `core/business_settings.py:194-220` |
| **L4** | Low-level | 🟠 Средний | pubsub без `socket_timeout` → «тихо мёртвый» подписчик → split-brain конфига | `core/redis_store.py:51-58` |
| **L5** | Low-level | 🟠 Средний | Unbounded рост очереди `sub:ipq` → OOM Redis → каскад на rate-limit | `stores/sub_cache.py:336` |
| **L6** | Low-level | 🟠 Средний | `/metrics`: рост `.db` per-PID + блокирующий mmap в loop, без auth | `core/metrics.py:217,273` |
| **L7** | Low-level | 🟠 Средний | Потеря фоновой рассылки (GC task) + TOCTOU на флаге `running` | `workers/broadcast.py:189` |
| **L8** | Low-level | 🟡 Низкий | Блокирующий файловый лог в loop + межпроцессная гонка ротации | `core/error_log.py:36-55` |
| **L9** | Low-level | ⚪ Уточнение | Потолок удержания lock-window в `add_device` ≈ N×3с (уточняет P3) | `panel/xray_api.py:58` |

---

# Секция 1. Security Audit

## S1 🔴 Высокий — Спуфинг `X-Forwarded-For` → обход IP-rate-limit

**Где:** `core/utils.py:9-26` (`real_ip`).

```python
# core/utils.py:18 — берётся ЛЕВЫЙ элемент XFF
xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
if xff:
    return xff
```

**Проблема.** nginx настроен как
`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`
(подтверждено: `appaz-vpn/nginx/appaz.conf:123`,
`ansible/roles/nginx/templates/sihavpn-deny-untrusted.conf.j2:8`). Директива
**дописывает** реальный IP клиента в конец списка, сохраняя всё, что клиент
прислал сам. То есть при запросе с заголовком `X-Forwarded-For: 1.2.3.4` nginx
отдаёт бэкенду `1.2.3.4, <настоящий_IP>`, а `real_ip()` берёт **левый** элемент —
`1.2.3.4`, **полностью подконтрольный атакующему**.

**Влияние.** `real_ip()` используется как ключ rate-limit и в антифроде:
- Логин: `api/web.py:2587` (`ratelimit.check("login_ip", ip)`) — **обход
  brute-force защиты пароля** (ротируя левый XFF, атакующий получает
  неограниченные попытки; bcrypt лишь замедляет, но не спасает при автоматизации).
- Регистрация: `api/web.py:2170` (`register_ip`) — **обход анти-спама**: исчерпание
  почтовой квоты Resend, накрутка welcome-бонусов/рефералки.
- Captcha `remote_ip`, а также аудит: `core/audit_log.py:109` — **отравление
  audit-лога** поддельными IP и обход IP-based антифрода.
- Admin-cookie привязан к `real_ip` (`api/admin/_common.py:140`) — IP-привязка
  ослаблена спуфингом.

**Рекомендация.** Доверять только заголовку, который выставляет **сама** доверенная
nginx (`X-Real-IP = $remote_addr`), а не произвольному XFF от клиента. Если
используете XFF — берите **правый** hop (добавленный nginx), а не левый.
Дополнительно — включить nginx `realip`-модуль с trusted-CIDR.

```python
def real_ip(request: Request) -> str:
    # nginx выставляет X-Real-IP = $remote_addr (непосредственный клиент nginx) —
    # это единственное НЕ подделываемое клиентом значение при текущей схеме.
    real = (request.headers.get("X-Real-IP") or "").strip()
    if real:
        return real
    # XFF от клиента можно подделать: берём ПОСЛЕДНИЙ hop (его дописал nginx),
    # а не первый. Только как fallback, если X-Real-IP не пришёл.
    xff = request.headers.get("X-Forwarded-For") or ""
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    if parts:
        return parts[-1]
    if request.client and request.client.host:
        return request.client.host
    return ""
```
> Если перед nginx стоит CDN (Cloudflare) — определить реальный IP через
> `CF-Connecting-IP` и настроить `set_real_ip_from` под сети CDN.

---

## S2 🟠 Средний — `verify=False` на канале к панелям → MITM крадёт креды

**Где:** `core/http_client.py:55` (`get_xray_client`), дубль в
`api/admin/servers.py:1099`, а также скрипты
(`tests/smoke_xray.py:201`, `scripts/migrate_to_per_device.py:274`,
`scripts/cleanup_orphans.py:152`).

```python
# core/http_client.py:55
_xray_client = httpx.AsyncClient(verify=False, ...)  # self-signed панелей
```

**Проблема.** TLS-верификация выключена для канала к 3x-ui панелям. По этому
каналу передаются **админ-креды панелей** (login/password / api_token). Хотя в
БД они теперь шифруются Fernet (`core/crypto.py`), «на проводе» они идут в
рамках непроверяемого TLS. Активный MITM между бэкендом и нодой может выдать
себя за панель, перехватить креды и инжектить ответы (подменить клиентов/инбаунды).

**Рекомендация.** Заменить `verify=False` на **пиннинг** самоподписанного
сертификата панели (хранить fingerprint/CA per-server, рядом с уже имеющимся
Fernet-полем), либо выпустить Let's Encrypt на панелях. Как временная мера —
хотя бы вынести исключение в один хелпер и залогировать факт небезопасного канала.

```python
# httpx поддерживает verify=<путь к CA> или ssl.SSLContext с пиннингом:
import ssl
ctx = ssl.create_default_context(cafile="/etc/siha/panel-ca.pem")
_xray_client = httpx.AsyncClient(verify=ctx, ...)
```

---

## S3 🟠 Средний — SSH к нодам без проверки host-key (MITM оркестрации)

**Где:** `core/config.py:141` (`NODE_SSH_KNOWN_HOSTS = ... or None`),
использование — `core/node_ssh.py:162` (`known_hosts=config.NODE_SSH_KNOWN_HOSTS`,
`None → без проверки host-key`). Комментарий в коде сам помечает `TODO pin`.

**Проблема.** При `known_hosts=None` asyncssh **не проверяет** ключ хоста →
классический MITM на канал SSH-оркестрации нод. Хотя ключ бэкенда ограничен
forced-command (root-шелл не получить), атакующий-посредник может видеть/подменять
операции провижна (bridge-UUID, конфиги инбаундов). Фича за флагом
`NODE_SSH_ENABLED` (по умолчанию off) — поэтому средний, а не высокий приоритет.

**Рекомендация.** Пинить host-key: заполнять `NODE_SSH_KNOWN_HOSTS` при заведении
ноды (в `scripts/setup_node_ssh_key.sh` уже раскладывается pubkey — туда же
добавить сбор host-key ноды) и передавать реальный путь в `asyncssh.connect`.

---

## S4 🟠 Средний — Admin-cookie без срока действия

**Где:** `api/admin/_common.py:136-152`.

```python
def _session_token(ip: str) -> str:
    payload = f"siha-admin-session-v2:{ip}".encode()
    return hmac.new(_SECRET, payload, hashlib.sha256).hexdigest()

def _is_authed(request: Request) -> bool:
    ...
    return bool(token) and hmac.compare_digest(token, expected)
```

**Проблема.** Токен админ-сессии — это `HMAC(ADMIN_SECRET, "…:{ip}")` **без
метки времени и срока**. Он не истекает никогда (пока не сменится IP или не
ротируется `ADMIN_SECRET`). Украденная кука (через лог, бэкап, XSS — см. S5)
валидна бессрочно. Также нет привязки к «эпохе»/nonce для мгновенного отзыва.

**Рекомендация.** Ввести срок и возможность отзыва — например, `TimedSerializer`
(как уже сделано для пользовательских сессий в `core/auth.py`) или встроить
`issued_at` в payload и проверять `now - issued_at < ADMIN_SESSION_TTL`.

```python
from itsdangerous import TimedSerializer, BadSignature, SignatureExpired
_admin_ser = TimedSerializer(config.ADMIN_SECRET, salt="siha-admin-session-v3")

def _session_token(ip: str) -> str:
    return _admin_ser.dumps({"ip": ip})

def _is_authed(request: Request) -> bool:
    token = request.cookies.get(COOKIE_NAME, "")
    try:
        data = _admin_ser.loads(token, max_age=config.ADMIN_SESSION_TTL_SEC)
    except (BadSignature, SignatureExpired):
        return False
    return bool(_admin_pwd_hash) and data.get("ip") == _real_ip(request)
```

---

## S5 🟠 Средний — Потенциальный stored-XSS в админ-дашборде

**Где:** `frontend/static/admin_dashboard.js` — **162** использования `innerHTML`.
Экранирование — хелпер `esc()` (`admin_dashboard.js:3076`).

```javascript
// admin_dashboard.js:3076
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,
  c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
```

**Проблема (эшелонированно).** Дашборд рендерит подконтрольные пользователю поля
(username, email, имя устройства, remark и т.п.) через `innerHTML`. Есть три
ослабляющих фактора:
1. **`esc()` не экранирует одинарную кавычку `'`** — если хоть один `innerHTML`
   использует атрибут в одинарных кавычках (`value='${esc(x)}'`), экранирование
   не спасёт от выхода из атрибута.
2. **CSP разрешает `script-src 'unsafe-inline'`** (`core/security_headers.py:33`,
   помечено как tech-debt) → CSP **не** является страховкой от XSS.
3. **162 точки** = защита держится на дисциплине «не забыть `esc()`». Одна
   пропущенная обёртка на пользовательском поле = хранимый XSS в браузере админа →
   компрометация админ-сессии (усугубляется S4 — кука бессрочна).

Проверенные точки (`admin_dashboard.js:378,1896,2583,3001`) используют `esc()`
корректно — но полный аудит всех 162 не входил в объём.

**Рекомендация.**
- Добавить `'` (и, желательно, `` ` ``) в `esc()`:
  ```javascript
  .replace(/[&<>"'`]/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;',
    '"':'&quot;',"'":'&#39;','`':'&#96;'}[c]));
  ```
- Перевести CSP на **nonce-based** (убрать `'unsafe-inline'` из `script-src`).
- Провести grep-аудит всех `innerHTML`, где в шаблон попадает переменная без
  `esc()`; предпочесть `textContent` там, где HTML не нужен.

---

## S6 🟡 Низкий — `X-Admin-Tier` берётся из заголовка запроса

**Где:** `api/admin/_common.py:155-168`.

```python
raw = (request.headers.get("X-Admin-Tier") or "").strip()
try:
    return int(raw)
except ValueError:
    return 0   # fail-safe deny
```

**Проблема.** Tier (2 = full-trust, пропускает email-2FA) читается из заголовка,
который **должен** выставлять nginx geo-блоком. Fail-safe корректен: прямое
подключение к `:8001` (bind на `127.0.0.1`) даёт tier 0 (deny). Но безопасность
пропуска 2FA целиком зависит от того, что nginx **перезатирает** любой
клиентский `X-Admin-Tier` (через `proxy_set_header X-Admin-Tier …`), а не
проксирует его насквозь. Если nginx сконфигурирован неверно — клиент, знающий
admin-пароль, отправит `X-Admin-Tier: 2` и обойдёт 2FA.

**Рекомендация.** Явно документировать/проверять, что боевой nginx **всегда**
`proxy_set_header X-Admin-Tier $sihavpn_access_tier;` (перезапись, не pass-through),
и не делать tier единственным гейтом для 2FA (например, требовать 2FA всегда,
кроме заранее заведённых доверенных сетей, подтверждённых на бэкенде).

---

## S7 🟡 Низкий — Webhook доверяет `status` из тела без server-to-server проверки

**Где:** `api/web.py:3736-3740` (+ `stores/payments.py:132`).

```python
provider_status = (body.get("status") or "").upper()
our_status = payments.map_provider_status(provider_status)
```

**Проблема.** Аутентификация callback — сравнение заголовков X-MerchantId/X-Secret
(constant-time, `stores/payments.py:340`), а сам **статус** берётся из тела запроса.
Сумма при этом безопасна (используется `payment_row["amount"]` из нашей БД, не из
тела) — это сильная сторона дизайна. Но если секрет Platega утечёт (он же
`PLATEGA_API_KEY`), атакующий сможет подтвердить свой pending-платёж поддельным
`CONFIRMED` без реальной оплаты.

**Рекомендация (defense-in-depth).** Перед начислением подтверждать статус
server-to-server через `payments.get_transaction(id)` (реконсайлер
`stores/payment_reconcile.py` уже делает именно так — переиспользовать этот путь
как источник правды и в webhook).

---

## S8 🟡 Низкий — Argument-injection в SSH-глаголах (за флагом)

**Где:** `core/node_ssh.py:47-59` (`build_command`) + `appaz-vpn/deploy/node-agent.sh:83`.

```python
# core/node_ssh.py: отвергаются \n \r \0, но НЕ пробел
if any(c in s for c in ("\n", "\r", "\0")):
    raise NodeSSHError("аргумент содержит управляющий символ")
parts.append(s)
return " ".join(parts)          # аргументы склеиваются пробелом
```
```bash
# node-agent.sh:83 — на ноде команда разбивается по пробелам
read -r -a ARGV <<<"$RAW"
```

**Проблема.** Аргумент, содержащий пробел, распадётся на ноде на **несколько**
позиционных аргументов (`read -a` делает word-splitting). Это позволяет
внедрить дополнительные токены глаголу. Эксплуатация ограничена: whitelist из
11 глаголов + пофайловая валидация (`relay-add-origin` проверяет `is_ipv4`,
`create-inbound` ждёт base64, `migrate-sockets` — whitelist флагов), а фича за
флагом `NODE_SSH_ENABLED` (off). Поэтому низкий приоритет, но это хрупкий контракт.

**Рекомендация.** В `build_command` отвергать и пробел/таб (либо base64-кодировать
все аргументы, как уже сделано для JSON-спеки `create-inbound`), чтобы сохранить
строгое 1:1 соответствие «аргумент бэкенда ↔ позиционный аргумент на ноде».

```python
if any(c in s for c in ("\n", "\r", "\0", " ", "\t")):
    raise NodeSSHError("аргумент содержит недопустимый символ (пробел/управляющий)")
```

---

## S9 🟡 Низкий — Логирование деталей сессии на уровне INFO

**Где:** `core/auth.py:116-136` (`read_session_token`).

```python
log.info("read_session check: uid=%s cookie_ep=%d current_ep=%d cookie_has_et=%s", ...)
log.info("read_session et check: cookie_et_prefix=%s redis_returned=%s", cookie_et[:8], redis_uid)
```

**Проблема.** На каждый аутентифицированный запрос в журнал (INFO) пишутся `uid`,
epoch-значения и префикс entry-token. Это (а) утечка идентификаторов сессий в
логи/бэкапы, (б) заметный шум в журнале на горячем пути.

**Рекомендация.** Понизить до `DEBUG` (или убрать префикс токена совсем) —
диагностическая ценность на боевом INFO минимальна.

---

## S10 🟡 Низкий — Fernet pass-through тихо сохраняет plaintext

**Где:** `core/crypto.py:60-97`.

**Проблема.** Если `SERVERS_FERNET_KEY` не задан, `encrypt()` **молча** возвращает
plaintext (pass-through). Удобно для dev, но на проде при случайно потерянном/
незаданном ключе пароли панелей запишутся в БД в открытом виде без единой ошибки.

**Рекомендация.** В боевом окружении делать fail-loud (или хотя бы Prometheus-метрику/
WARNING при каждой записи в pass-through), чтобы отсутствие ключа не проходило тихо.

---

## S-info — прочие заметки
- `core/config.py:859`: `SERVER{i}_PASSWORD` по умолчанию `"admin"` — только для
  legacy `.env`-миграции (не боевой путь), но лучше убрать дефолт.
- `api/admin_app.py:102-108`: `admin_csrf_middleware` активен только при заданном
  `MAIN_DOMAIN`; убедиться, что на проде он задан (иначе Origin-check выключен).

---

## S11 🟠 Средний — Гонка N-HWID: TOCTOU-обход лимита шаринга (НОВОЕ, Фаза 2)

**Где:** `api/web.py::_hwid_gate`, ветка N-HWID (месячные обход/СВОБОДА-подписки),
строки **781-789**.

**Цепочка вызовов.** `GET /sub/{device_id}` (`api/web.py:1431`) →
`_hwid_gate(pool, device_id, fp)` (`:728`) → для месячной подписки
`cap = devices.user_count` → claim-запрос свободного слота:

```sql
-- api/web.py:782-788 (выполняется одиночным fetchval = автокоммит, без FOR UPDATE)
WITH cur AS (SELECT count(*) AS c FROM device_hwids WHERE device_id = $1)
INSERT INTO device_hwids (device_id, hwid)
SELECT $1, $2 FROM cur WHERE cur.c < $3      -- $3 = cap
ON CONFLICT (device_id, hwid) DO NOTHING
RETURNING hwid
```

**Проблема (race condition).** Запрос не обёрнут в транзакцию и не берёт
`FOR UPDATE` на строке `devices`. Под READ COMMITTED (дефолт asyncpg) два
конкурентных `/sub` с **разными** hwid, когда занято `cap-1` слотов (один
свободен), **оба** читают `count = cap-1`, оба проходят `cur.c < cap`, оба
вставляют разные hwid (конфликта по PK нет) → в таблице становится `cap+1`
строк. `ON CONFLICT` защищает лишь от повторной вставки ОДНОЙ И ТОЙ ЖЕ пары
`(device_id, hwid)`, но **не сериализует проверку счётчика**.

**Влияние.** Обход платного лимита «подписка на N человек». Ключевое: успешно
занятый в гонке hwid **сохраняется навсегда** — на следующих `/sub` он уже
`known` → всегда разрешён. Повторяя гонку, можно накапливать слоты → шаринг
сверх оплаченного тира (revenue leak / anti-abuse bypass). Одиночный путь
(`cap<=1`, `api/web.py:757-763`) НЕ подвержен — там атомарный
`UPDATE … WHERE id=$5 AND hwid IS NULL`. Комментарий в коде «Занять свободный
слот атомарно» вводит в заблуждение: против РАЗНЫХ hwid claim не атомарен.

**Рекомендация.** Сериализовать claim per-device — взять `FOR UPDATE` на строку
`devices` (или `pg_advisory_xact_lock` по `device_id`) в транзакции ПЕРЕД
`count`+`INSERT`. Контеншн ничтожен (конкуренция только внутри одной подписки).

```python
async with pool.acquire() as conn:
    async with conn.transaction():
        # Сериализуем claim для этого устройства — конкурентные /sub ждут.
        await conn.execute("SELECT 1 FROM devices WHERE id = $1 FOR UPDATE", device_id)
        cnt = await conn.fetchval(
            "SELECT count(*) FROM device_hwids WHERE device_id = $1", device_id)
        if await conn.fetchval(
            "SELECT 1 FROM device_hwids WHERE device_id=$1 AND hwid=$2", device_id, hwid):
            return (False, hwid)               # уже известен
        if cnt >= cap:
            return (True, None)                # лимит честно исчерпан
        await conn.execute(
            "INSERT INTO device_hwids (device_id, hwid) VALUES ($1,$2) "
            "ON CONFLICT DO NOTHING", device_id, hwid)
        return (False, hwid)
```

---

## S12 🟡 Низкий — Rate-limit fail-open на auth-лимитерах при сбое Redis (НОВОЕ, Фаза 2)

**Где:** `core/ratelimit.py:139-150` (декларация в докстринге — `:28-31`).

```python
# core/ratelimit.py: при исключении Redis
if rule.fail_mode == "open":            # login / register / sub
    return RateLimitResult(allowed=True, reputation=100, ...)   # ПРОПУСКАЕМ
else:                                    # admin_login / admin_2fa
    return RateLimitResult(allowed=False, retry_after=60, ...)  # ОТКАЗ
```

**Проблема.** Для `login`/`register`/`sub` — `fail_mode='open'`: при
недоступности Redis лимитирование **отключается целиком**. Это осознанный
trade-off (не блокировать вход всем при хиккапе Redis), и admin-путь корректно
`fail-closed`. Но во время сбоя/деградации Redis IP- и email-лимиты логина
исчезают → окно для brute-force/спама. В связке с **S1** (спуфинг XFF обходит
лимит и БЕЗ сбоя Redis) это вторичный, но реальный фактор.

**Рекомендация.** Fail-open допустим, но: (а) поднять алерт/метрику на события
«Rate-limit Redis fail (open)» (сейчас только `log.warning`), чтобы всплеск был
виден; (б) для auth-лимитеров рассмотреть страховочный локальный (in-process)
лимит на время Redis-даунтайма.

---

# Секция 2. Performance Audit

## P1 🟠 Средний — bcrypt блокирует event-loop (не вынесен в threadpool)

**Где:** `core/auth.py:40,47` и `core/security_utils.py:29,38`; вызовы на горячем
async-пути: `api/web.py:2636` (логин), `api/web.py:2786` (смена пароля),
`api/admin/auth.py:81` (admin-логин), + register/verify.

```python
# core/auth.py:47 — синхронный bcrypt внутри async-хендлера
def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
```

**Проблема.** bcrypt с cost=12 — это **~250 мс чистого CPU**. Вызов синхронный,
без `run_in_executor`/`asyncio.to_thread` (проверено grep'ом — их нет нигде). На
однопоточном event-loop uvicorn это **блокирует весь worker** на ~250 мс за
попытку: конкурентные логины сериализуются, а все прочие запросы (в т.ч. `/sub`,
health) на этом воркере ждут. В связке с S1 (обход IP-rate-limit) это ещё и
вектор мини-DoS — поток «неверных паролей» пережигает CPU воркера.

**Рекомендация.** Выносить bcrypt в threadpool:

```python
import asyncio

async def verify_password(plain: str, hashed: str) -> bool:
    if not hashed:
        return False
    try:
        return await asyncio.to_thread(
            bcrypt.checkpw, plain.encode("utf-8"), hashed.encode("utf-8"))
    except (ValueError, TypeError):
        return False
```
> Аналогично для `hash_password`, `admin_password_check` и вызовов на строках
> `api/web.py:2636/2786`, `api/admin/auth.py:81` (сделать их `await`).
> Ресурсный контекст (2 vCPU, цель до 100k юзеров) делает это тем более важным.

---

## P2 🟡 Низкий — `/sub`: лишний DB-коннект на cache-miss

**Где:** `api/web.py:1553` и `api/web.py:1586`.

```python
async with app.state.db.acquire() as conn:
    device = await conn.fetchrow("""SELECT ... FROM devices d JOIN users u ... """, device_id)
...
async with app.state.db.acquire() as conn:            # второй acquire
    stopped = await conn.fetchval(
        "SELECT COALESCE(subscription_stopped, FALSE) FROM users WHERE user_id=$1",
        device["user_id"])
```

**Проблема.** На каждый cache-miss `/sub` берётся **второй** коннект из пула ради
одной колонки `subscription_stopped`, хотя первый запрос уже джойнит `users u`.
Лишний round-trip + acquire на горячем пути.

**Рекомендация.** Добавить `COALESCE(u.subscription_stopped, FALSE) AS subscription_stopped`
в первый `SELECT` и убрать второй блок. Мелочь, но `/sub` — самый частый эндпоинт.

---

## P3 🟠 Средний — Долгая DB-транзакция + advisory-lock поверх xray-HTTP (НОВОЕ, Фаза 2)

**Где:** `stores/device_service.add_device` (`:289-290` — `conn.transaction()` +
`db.lock_user`) и аналогично `update_device_key`. Код сам помечает это
tech-debt'ом: «xray HTTP-вызовы тоже под lock'ом… Sprint 4.A разделит DB-tx и
xray-HTTP… тогда lock-window станет короче».

**Цепочка.** `POST /api/device/add` (`api/web.py:3156`) →
`device_service.add_device` открывает транзакцию + берёт advisory-lock на
`user_id`, ВНУТРИ неё делает сетевые HTTP-вызовы к панелям (провижн клиента, с
ретраями `xray_retry`) и только потом commit.

**Проблема (конкурентность/ресурсы).** Пулированный DB-коннект и per-user
advisory-lock удерживаются всё время многосекундного провижна. Под нагрузкой
(add_device / «обновить ключ» / смена тарифа) это:
- держит backend-коннект PgBouncer открытым секундами — на 2 vCPU и небольшом
  пуле риск **исчерпания пула** с каскадом на весь сервис (в т.ч. `/sub`, health);
- сериализует операции одного юзера на секунды при тормозящей/ретраящей панели.

**Рекомендация.** Разнести на две фазы: (1) короткая DB-tx — бронь/списание под
локом и commit; (2) провижн панелей ВНЕ tx, доводя до согласованности уже
существующей retry-mesh (`xray_retry`/`xray_reconcile`, источник правды —
`assigned_server_ids`). Это ровно то, что запланировано (Sprint 4.A). Пока
нагрузка мала — держать HTTP-таймауты к панелям жёсткими, чтобы ограничить
lock-window.

---

## P4 🟡 Низкий — Массовый `UPDATE devices` при каждом рестарте `sihaweb` (НОВОЕ, Фаза 2)

**Где:** `api/web.py:97-100` (в `lifespan`).

```python
await conn.execute(
    "UPDATE devices SET links_updated_at = NULL WHERE links_updated_at IS NOT NULL")
```

**Проблема (масштабируемость).** На старте web-процесса — полная инвалидация
кэша подписок: запись почти во все активные строки `devices`. На 100k устройств
это заметная WAL-нагрузка/write-amplification на КАЖДЫЙ деплой/рестарт.
Функционально корректно (ленивый ресинк на следующем `/sub`), но не бесплатно
при масштабе.

**Рекомендация.** Предпочесть дешёвую инвалидацию: bump глобального «cache epoch»
в Redis (сравнивать при чтении `/sub`) вместо переписывания всей таблицы, либо
инвалидировать точечно только реально изменившиеся устройства. На текущих
объёмах не критично — вопрос к росту базы.

---

## P5 🟡 Низкий — Телеметрия-task на каждый `/sub`, включая cache-hit (НОВОЕ, Фаза 2)

**Где:** `api/web.py:686-708` (`_capture_sub_telemetry` → `asyncio.create_task`).

**Проблема.** `/sub` — самый частый эндпоинт; телеметрия пишется fire-and-forget
на КАЖДЫЙ запрос (включая cache-hit). Задачи корректно удерживаются от GC (это
плюс, см. Фаза 2 §4.1), но под бурстом при медленной БД каждая
`telemetry_store.record` берёт коннект пула и конкурирует с боевыми запросами.
Гейт `SUB_TELEMETRY_ENABLED`; фича помечена как «этап исследования».

**Рекомендация.** Для боевого режима — сэмплирование (1 из N), батч-запись или
отдельный небольшой пул/очередь под телеметрию, чтобы она не конкурировала с
выдачей подписки. По завершении «этапа исследования» — выключить.

---

## P-positive — что уже сделано хорошо (не трогать)
Архитектура **осознанно бюджетна** под маленький сервер:
- Redis-кэш `/sub` (полная сборка только на miss), TTL из business_settings.
- Materialized views `user_topup_stats` / `user_traffic_total` вместо тяжёлых
  per-request агрегаций; REFRESH по расписанию.
- Карта нагрузки серверов кэшируется на 24ч (`SUB_LOAD_ORDER_TTL_SEC`) — один
  `GROUP BY`/сутки, а не на каждый `/sub`.
- IP-tracking через Redis ZSET (sliding-window) + write-behind в БД.
- Fire-and-forget телеметрия и уведомления (не блокируют commit платежа).
- Singleton `httpx.AsyncClient` (keep-alive, экономит 150-300 мс на запрос).
- Батч-cleanup через `ctid` + `LIMIT`; SQL с окном по времени (не полный скан).
- Нет блокирующих `requests`/`time.sleep` в async-коде; везде asyncpg + httpx.

**Рекомендация к проверке:** подтвердить наличие индексов под окна и частые
lookups — `payments(provider_payment_id)`, `device_ip_log(device_id, seen_at)`,
`device_traffic_snapshots(...)`, `notification_log(user_id, kind, ref_key)` — на
100k юзерах их отсутствие «выстрелит» именно на retention/дедуп-запросах.

---

# Секция 3. Refactoring & Code Review

## R1 — Гигантские файлы (нарушение SRP, риск для поддержки/тестов)

| Файл | Строк | Замечание |
|------|------:|-----------|
| `api/web.py` | **9604** | Роутинг + бизнес-логика + **инлайновый HTML** (напр. `4634+`, `9396`) в одном модуле |
| `bot/bot.py` | 4328 | Все хендлеры/FSM/меню в одном файле |
| `panel/xray_api.py` | 2818 | Клиент панелей + сборка ссылок + резолв серверов |
| `stores/users_store.py` | 2594 | Юзеры + балансы + рефералка + сессии + партнёрка |
| `stores/device_service.py` | 2099 | Устройства + панели + ребаланс + бонусы + free-days |
| `scripts/migrate.py` | 1797 | Все миграции (ожидаемо для migrate) |

**Рекомендация.** Прецедент уже есть: `admin_panel.py` (был моно-файл на 3428 стр.)
успешно распилен в пакет `api/admin/*` по логическим роутерам. **Тот же приём
напрашивается для `api/web.py`**: вынести `auth`, `devices`, `payments`,
`partner`, `subscription`, `cabinet` в отдельные `APIRouter`-модули, а огромные
инлайновые HTML-строки — в `frontend/*.html` (как уже сделано для админки). Это
не меняет поведение, но радикально улучшает читаемость/тестируемость.

## R2 — Мёртвый / legacy-код (точные локации для последующей уборки)

> Все — кандидаты на удаление; каждый перед удалением стоит перепроверить на
> отсутствие внешних вызовов (grep по имени).

| Локация | Что | Примечание |
|---------|-----|-----------|
| `stores/users_store.py:325` | Функция, помеченная `REG-042 deprecated` | «раньше помечал ВСЕ identity…» — заменена |
| `core/metrics.py:123` | Метрика «больше не используется, заменён на `referral_cpa_topup`» | мёртвая метка |
| `core/error_log.py:38` | Параметр `conn` «оставлен для совместимости, не используется» | подпись можно почистить |
| `api/web.py:5968` | Аргумент `token=""` «больше не используется — оставлен для совместимости» | dead-параметр |
| `scripts/migrate.py:118` + таблица `bypass_ips` | «deprecated — заменено на `domain_pool`, таблица оставлена для бэкап-чтения» | таблицу можно вывести из активного пути |

## R3 — DRY / SOLID / altitude

- **DRY.** Небезопасный `httpx.AsyncClient(verify=False, ...)` продублирован в
  `api/admin/servers.py:1099` и в трёх скриптах вместо единого
  `core.http_client.get_xray_client()`. Свести к одной точке (заодно упростит
  фикс S2 — пиннинг в одном месте).
- **SOLID / разделение ответственности.** `api/web.py` смешивает три уровня
  (HTTP-роутинг, генерация HTML, бизнес-логика). Инлайновые HTML-простыни
  (`api/web.py:4634+`, `9396`, страницы `/privacy`/`/terms`/`/pricing`) —
  кандидаты на вынос в шаблоны.
- **Позитив (сохранить как образец).** Правильно вынесены и покрыты тестами
  чистые функции: `stores/billing.fit_device_count`, `stores/prorate.*`,
  `web._compute_sub_status`, `stores/bypass.plan_monthly_actions`,
  `core/node_ssh.build_command/parse_result`, `workers/traffic_collector`
  (`last_online_*`). Это ровно тот подход («правило зашитое в SQL/HTML → вынести
  в чистую функцию + тест»), который стоит применять и к новому коду.
- **Заметка (не проблема).** `SELECT *` встречается только на маленьких таблицах
  по PK/UNIQUE (`users`, `servers`, `domain_pool`) — на производительность не
  влияет; на очень широких таблицах в будущем предпочитать явный список колонок.

---

# Фаза 2 — кросс-валидация, самопроверка и корректировки

Второй проход посвящён неочевидным связям и самопроверке рекомендаций Фазы 1:
что подтвердилось, что было упущено/переоценено и безопасны ли предложенные правки.

## 4.1 Что подтвердилось при углублении (verified positives)
Эти места специально перепроверены на гонки/логические дыры — **проблем нет**,
трогать не нужно (важно как «не-регресс» для будущих правок):
- **Нет IDOR по устройствам.** Все `/api/device/*` передают `user_id` в
  `device_service`, а тот строго скоупит: `WHERE id=$1 AND user_id=$2`
  (`delete_device:643`, `update_device_key:709`, `buy_gb:1972`) либо
  `device["user_id"] != user_id` (`change_device_plan:926`, `set_auto_renew:1208`,
  `resume_device:1241`). `/api/applink` — `WHERE id=$1 AND user_id=$2` (`:3383`).
- **Списание баланса конкурентно-безопасно.** `charge_balance` (`:2184`) —
  `SELECT … FOR UPDATE` + кламп к доступному (не уходит в минус, не двойное
  списание); `add_device` сериализует check→charge под `lock_user`; `add_balance`
  — атомарный инкремент `col = col + $1`. TOCTOU нет.
- **Партнёрский сейф.** `create_withdrawal`/`transfer_to_balance` — `lock_user` +
  пере-чтение доступного под локом → нет двойного вывода одних и тех же средств.
- **Платёжный webhook.** Идемпотентен (`FOR UPDATE` + повторная проверка статуса
  под локом), сумма из нашей записи, `lock_two_users` deadlock-safe.
- **Fire-and-forget задачи** (`_PULL_GC_TASKS`/`_TELEMETRY_TASKS`) держат ссылки +
  `add_done_callback(discard)` — классического бага «GC незавершённой задачи» нет.

## 4.2 Пробелы Фазы 1, закрытые сейчас (честная самокритика)
- **Не был проанализирован уровень авторизации (IDOR).** Первый проход
  сосредоточился на аутентификации/секретах, но не проверял принадлежность
  ресурсов пользователю. Пробел закрыт (см. 4.1 — дыр не найдено).
- **Не анализировались состояния гонки** (кроме упоминания локов в платежах).
  Второй проход дал реальную находку **S11 (гонка N-HWID)** и подтвердил
  безопасность денежных путей.
- **Не были задокументированы скрытые зависимости** (триггер `devices_history`,
  4 hot-reload-подписчика на старте, fail-режимы Redis, eventual-consistency
  БД↔панель). Добавлены в `SERVICE_MAP.md` (новый §13).

## 4.3 Переоценённая рекомендация (корректировка)
- **S7 (webhook без server-to-server проверки) → ослаблена до «инфо».** При
  углублении: заголовок `X-Secret` в callback — это тот же `PLATEGA_API_KEY`, что
  и для исходящих вызовов. Значит, кто способен подделать callback, тот уже
  владеет API-ключом (и имеет более прямые способы навредить). Инкрементальный
  риск минимален; переподтверждение через `get_transaction` — приятный
  defense-in-depth, но **не дыра**. В Фазе 1 акцент был слегка завышен — понижаю.

## 4.4 Безопасны ли правки Фазы 1? (re-validation фиксов)
- **P1 (bcrypt → `asyncio.to_thread`)** — безопасно и реально помогает: C-реализация
  bcrypt освобождает GIL, поэтому хеширование уходит с event-loop и параллелится
  по ядрам. Нюансы: (а) дефолтный пул потоков ограничен (~`min(32, cpu+4)`) → при
  флуде очередь потоков растёт, но это лучше блокировки loop и ограничено
  rate-лимитом; (б) `verify_password`/`admin_password_check` станут `async` →
  поправить ВСЕ вызовы на `await` (`api/web.py:2636,2786`, `api/admin/auth.py:81`).
  Производительность не ломает — улучшает.
- **S1 (не доверять левому XFF)** — безопасно, с уточнением: фикс исходит из схемы
  «один доверенный прокси (nginx)». При появлении CDN/второго прокси брать реальный
  IP из `CF-Connecting-IP` / считать доверенные hop'ы, иначе снова можно подделать.
  nginx уже выставляет `X-Real-IP` (`$remote_addr`) — на него и опираться; правый
  hop XFF — как fallback.
- **S4 (TimedSerializer для admin-cookie)** — безопасно, но сменит формат токена →
  все текущие admin-сессии инвалидируются один раз (админ перелогинится); требует
  новый конфиг `ADMIN_SESSION_TTL_SEC`. Сравнение по IP берёт тот же (исправленный
  по S1) `real_ip` — согласованно.
- **P2 (слить два запроса `/sub`)** — безопасно и даже улучшает консистентность
  (один снимок `users` вместо двух чтений подряд); поведение не меняется.
- **R1 (распил `web.py`)** — безопасно только при сохранении порядка middleware
  (`security_headers` → `csrf`) и списка `_CSRF_EXEMPT_PREFIXES`; выносить роутеры
  инкрементально, сверяясь с `SERVICE_MAP §7` и startup-хуками `lifespan`
  (§13.2), чтобы не разорвать подписчиков hot-reload.

---

# Phase 3: Low-Level & Extreme Edge Cases

Находки третьего прохода: проявляются под нагрузкой, при сетевых обрывах и в
редких таймингах. Для каждой — **точный сценарий отказа** и строгое решение.
Контекст: прод 2 vCPU / 4 ГБ, uvicorn-воркеры однопоточны, один инстанс Redis
с несколькими логическими БД.

---

## L1 🔴 Высокий — Неатомарная запись конфигов → частичное чтение залипает в кэше `/sub`

**Где:** `stores/config_files.py:147-148`.

```python
# Резервная копия
if os.path.exists(path):
    shutil.copy2(path, path + ".bak")

with open(path, "w", encoding="utf-8") as f:   # ← truncate до 0 байт ЗДЕСЬ
    f.write(content)                            # ← содержимое появляется ПОЗЖЕ
# нет f.flush() / os.fsync() / os.replace() / flock
```

`open(path, "w")` **немедленно усекает файл до нуля**, и только потом пишет.
Между этими моментами файл на диске **пуст или обрезан**. Нет atomic rename, нет
`fsync`, нет файловой блокировки.

**Точный сценарий №1 (деградация маршрутизации, залипающая в кэше).**
1. Админ нажимает «Сохранить» на `core/routing.json` (правила HAPP —
   `DirectSites`/`ProxySites`, десятки-сотни КБ).
2. `open(..., "w")` усекает файл. Начинается запись.
3. В это окно приходит `GET /sub/{device_id}` с **cache-miss**. На пути сборки
   JSON-подписки вызывается `xray_json.load_routing_config()`
   (`api/web.py:1361` и `:1409`) — **кэша нет, файл читается с диска каждый раз**.
4. `json.load` получает пустой/обрезанный файл → бросает → `except Exception`
   → `return None` (`xray_json.py:236-238`).
5. Подписка собирается со **встроенным дефолтным routing** вместо боевого.
6. **Этот результат кладётся в Redis-кэш `/sub`** на `sub_cache_ttl_sec`
   (дефолт 60с) → до минуты клиенты получают конфиг без боевых правил
   маршрутизации. Симптом у юзера — «пинг есть, интернета нет» / трафик идёт не
   через те каналы. В логах — одна строка `warning`, никакой ошибки в админке:
   админ видит «Сохранено».

**Точный сценарий №2 (тихая потеря всех бизнес-настроек).**
Если процесс `sihaadmin` падает (OOM-killer, `systemctl restart` в момент
сохранения) или диск заполняется **между truncate и завершением write** —
`business_settings.json` остаётся **пустым**. Дальше `business_settings._load()`
получает `JSONDecodeError` → `_settings = {}` (см. L2) → **все** бизнес-значения
(бонусы, цены, лимиты, комиссии, feature-флаги `SUB_*`) молча падают в дефолты
`.env`/`config.py` на всех процессах. Восстановление возможно только из `.bak`
вручную — и только если админ заметил.

**Точный сценарий №3 (потеря `.bak`).** `.bak` перезаписывается **перед каждой**
записью. Два быстрых сохранения подряд (или повторный клик) → `.bak` содержит
уже испорченную версию; исходник потерян безвозвратно.

**Строгое решение.** Атомарная публикация через tmp + `fsync` + `os.replace`
(атомарный rename на POSIX) + fsync каталога, плюс `flock` от конкурентных
писателей и версионный бэкап:

```python
import os, json, tempfile, fcntl, time

def save_file(name, content):
    path = _safe_path(name)
    meta = EDITABLE[name]
    if meta["kind"] == "json":
        json.loads(content)                      # валидация до записи (как было)

    d = os.path.dirname(path)
    # 1) Взаимное исключение писателей (между процессами тоже).
    lock_path = path + ".lock"
    with open(lock_path, "w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        # 2) Версионный бэкап (не перезаписываем единственный .bak).
        if os.path.exists(path):
            os.replace(path, f"{path}.bak")      # atomic; при желании — .bak.<ts>
        # 3) Пишем в tmp В ТОЙ ЖЕ директории (os.replace атомарен только в рамках FS).
        fd, tmp = tempfile.mkstemp(dir=d, prefix=os.path.basename(path) + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())             # содержимое реально на диске
            os.replace(tmp, path)                # ← АТОМАРНАЯ подмена, читатель
                                                 #   никогда не видит пустой файл
            dfd = os.open(d, os.O_DIRECTORY)     # fsync каталога — чтобы rename
            try:                                 #   выжил при потере питания
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    return {"saved": True, "restart": meta["restart"]}
```

Дополнительно — снять блокирующее чтение с горячего пути: кэшировать
`load_routing_config` в памяти с инвалидацией по тому же Redis pub/sub, что
уже используется для `business_settings` (иначе каждый cache-miss `/sub` делает
синхронный `open`+`json.load` в event loop).

---

## L2 🟠 Средний — Битый JSON обнуляет ВСЕ бизнес-настройки вместо сохранения предыдущих

**Где:** `core/business_settings.py:75-89`.

```python
try:
    with open(PATH, encoding="utf-8") as f:
        data = json.load(f)
except Exception as e:
    log.error("business_settings.json битый (%s) — использую fallback (.env / defaults)")
    _settings = {}          # ← ПОТЕРЯ всех рабочих значений
    return
```

**Сценарий.** Файл стал невалидным (частичное чтение из L1, ручная правка по
SSH, обрезание при заполненном диске). `_load()` вызывается:
- при импорте `config.py` в **каждом** процессе;
- по Redis-invalidate — **одновременно во всех процессах**.

Результат: `_settings = {}` → `config.BONUS_SUBSCRIBE`, цены, комиссии, лимиты и
`SUB_*`-флаги мгновенно уезжают в дефолты **на всём парке процессов**. Биллинг
продолжает работать — но по другим числам. Это «тихое» изменение
тарификации/бонусов: ни одной ошибки в UI, только `log.error` в journald.

**Строгое решение.** Никогда не обнулять уже загруженный конфиг: битый файл —
причина **сохранить** последнее рабочее состояние и громко сигналить.

```python
except Exception as e:
    log.error("business_settings.json битый (%s) — ОСТАВЛЯЮ предыдущие значения "
              "(%d ключей). Файл НЕ применён.", e, len(_settings))
    metrics.config_load_failures_total.labels(file="business_settings").inc()
    return                  # _settings не трогаем
```
(То же для `_load()` при `not isinstance(data, dict)`.) Плюс алерт на метрику —
иначе расхождение обнаружится только по жалобам юзеров.

---

## L3 🟠 Средний — Busy-loop реконнекта pub/sub при «чистом» выходе из `listen()`

**Где:** `core/business_settings.py:194-220`; **тот же паттерн** в
`stores/sub_settings.py:210` и `bot/bot_content.py:1014` (скопирован по докстрингу).

```python
while True:
    client = None
    try:
        client = redis_store.create_pubsub_client()
        ps = client.pubsub()
        await ps.subscribe(_INVALIDATE_CHANNEL)
        async for message in ps.listen():        # ← если генератор просто ЗАКОНЧИТСЯ,
            ...                                   #   исключения НЕ будет
    except _aio.CancelledError:
        raise
    except Exception:
        await _aio.sleep(5)                      # ← backoff ТОЛЬКО на исключении
    finally:
        if client is not None:
            await client.aclose()
```

**Точный сценарий.** Redis закрывает соединение **штатно, без ошибки**:
`timeout` в `redis.conf`, `CLIENT KILL`, достигнут `maxclients`, graceful
рестарт Redis. Тогда `async for ps.listen()` завершается нормально → `except`
не срабатывает → **`await sleep(5)` пропускается** → `finally` закрывает клиент
→ `while True` немедленно идёт на новую итерацию → новый TCP-connect +
`SUBSCRIBE` + закрытие → и снова, **без единой задержки**.

Последствия за секунды:
- **100% одного ядра из двух** в цикле connect/subscribe/close;
- шквал новых соединений к Redis (`create_pubsub_client` — клиент **без
  ограничения пула**), умножается на 3–4 подписчика × число процессов
  (uvicorn-воркеры + admin + bot + 2 worker'а) → упираемся в `maxclients`;
- как только Redis отказывает в соединениях — **разом деградируют**
  rate-limit (а он **fail-open** → brute-force открыт, см. S12), `sub_cache`
  (все `/sub` идут в БД) и очереди arq.

То есть штатный рестарт Redis способен превратиться в самоподдерживающийся
отказ приложения.

**Строгое решение.** Гарантировать задержку на **каждой** итерации и добавить
экспоненциальный backoff с jitter:

```python
import random
backoff = 1.0
while True:
    client = None
    try:
        client = redis_store.create_pubsub_client()
        ps = client.pubsub()
        await ps.subscribe(_INVALIDATE_CHANNEL)
        backoff = 1.0                             # успешная подписка — сброс
        async for message in ps.listen():
            if message and message.get("type") == "message":
                _load()
        log.warning("pubsub listen() завершился без ошибки — реконнект")
    except _aio.CancelledError:
        raise
    except Exception as e:
        log.warning("pubsub crashed: %s", e)
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass
    # ← ВНЕ try/finally: задержка применяется в ЛЮБОМ пути выхода
    await _aio.sleep(backoff + random.uniform(0, 0.5))
    backoff = min(backoff * 2, 30.0)
```
Исправить во всех трёх местах + метрика `pubsub_reconnects_total` с алертом на
скорость реконнектов.

---

## L4 🟠 Средний — pubsub без `socket_timeout` → «тихо мёртвый» подписчик → split-brain конфигурации

**Где:** `core/redis_store.py:51-58`.

```python
return Redis(
    host=..., port=..., db=...,
    decode_responses=True,
    socket_keepalive=True,
    health_check_interval=30,
    # ← НЕТ socket_timeout и socket_connect_timeout
    #   (в get_redis() они есть: socket_timeout=2)
)
```

**Точный сценарий.** NAT-таблица/файрвол/облачный LB **молча** выбрасывают
established TCP-соединение — без `RST` и без `FIN` (типично при простое: канал
invalidate может молчать сутками). Тогда:
1. `async for ps.listen()` ждёт данных в `recv()` — **без `socket_timeout` это
   ожидание бесконечно**.
2. `health_check_interval=30` должен послать `PING`… но чтение ответа на PING
   идёт через тот же сокет **без таймаута** → зависает тоже.
3. Исключения нет → `except`/`finally` не срабатывают → реконнекта нет. Task
   формально «живой» (`_subscriber_task.done() == False`), поэтому
   `start_subscriber()` при повторном вызове его не заменит.

Последствие — **split-brain конфигурации**: процесс навсегда остаётся со старым
`_settings`. Админ меняет бонус/цену/комиссию → `sihaweb` подхватил, `sihabot`
(или один из воркеров) нет. Юзер видит **разные цены в боте и на сайте**;
списание считается по одним числам, а UI показывает другие. Для `SUB_*`-флагов
— разное поведение `/sub` между воркерами одного сервиса (запрос попал на
«мёртвый» воркер — получил старый формат подписки). Диагностика крайне тяжёлая:
ошибок нет, метрик нет, задача «работает».

**Строгое решение.**

```python
return Redis(
    host=config.REDIS_HOST, port=config.REDIS_PORT, db=...,
    decode_responses=True,
    socket_keepalive=True,
    health_check_interval=30,
    socket_timeout=15,            # < 2×health_check: зависшее recv() упадёт в
                                  # TimeoutError → except → реконнект (L3)
    socket_connect_timeout=5,
)
```
Плюс **liveness подписчика** как наблюдаемая величина: обновлять
`Gauge('config_subscriber_last_msg_ts')` при каждом сообщении/успешном PING и
алертить, если значение не растёт дольше N минут. И дополнительно — страховка
от расхождения: периодический (раз в 5–10 мин) безусловный `_load()` по mtime
файла, чтобы потеря invalidate не приводила к бессрочному дрейфу.

---

## L5 🟠 Средний — Unbounded рост очереди `sub:ipq` → OOM Redis → каскадный отказ

**Где:** производитель `stores/sub_cache.py:330-338`, потребитель `:341-350`.

```python
async def enqueue_ip_write(device_id, ip):
    r = await _get_redis()
    await r.lpush(_IPQ_KEY, json.dumps({"d": device_id, "ip": ip}))   # без LTRIM/LLEN

# drain: раз в 30с, LPOP count=IPQ_DRAIN_MAX(5000)
```

Комментарий в коде называет `IPQ_DRAIN_MAX` «защитой от unbounded memory», но он
ограничивает **размер батча**, а не длину очереди. Реальная ёмкость дренажа:
**5000 / 30с ≈ 166 записей/с**.

**Точный сценарий №1 (деградация воркера).** `sihaworker@1/@2` упал/висит (или
arq-cron не выполняется — например, из-за L3, выевшего Redis-соединения).
`/sub` продолжает вызывать `enqueue_ip_write` на **каждый** не-exempt запрос.
Дренажа нет вообще → LIST растёт монотонно. При ~100 rps на `/sub` это ~360k
записей/час × ~60 байт ≈ **20+ МБ/час только на эту очередь**, бесконечно.
Redis (4 ГБ на всю машину, делимый с Postgres) упирается в память →
`maxmemory`-eviction или OOM. И тогда **одновременно** падают:
- rate-limit → а он **fail-open** → защита от brute-force логина исчезает (S12);
- `sub_cache` → каждый `/sub` идёт в Postgres полным путём → лавина на БД;
- очереди arq → фоновые задачи (в т.ч. сам drain) не работают → петля усиливается.

**Точный сценарий №2 (штатный рост).** Даже при живом воркере, если поток
уникальных IP на `/sub` превышает 166/с — очередь растёт **монотонно и
безвозвратно**: drain физически не догоняет продюсера. На цели «100k юзеров»
с периодическим опросом подписки это достижимо.

**Строгое решение.** IP-лог — вспомогательные данные (sliding-window счёт ведёт
ZSET), поэтому корректно **дропать старейшее** и сделать длину наблюдаемой:

```python
IPQ_MAX_LEN = 100_000     # потолок очереди (~6 МБ) — дальше дропаем старейшее

async def enqueue_ip_write(device_id: str, ip: str) -> None:
    try:
        r = await _get_redis()
        pipe = r.pipeline(transaction=False)
        pipe.lpush(_IPQ_KEY, json.dumps({"d": device_id, "ip": ip}))
        pipe.ltrim(_IPQ_KEY, 0, IPQ_MAX_LEN - 1)   # хвост (старейшие) отсекается
        await pipe.execute()
    except Exception as e:
        log.warning("enqueue_ip_write fail: %s", e)
```
Плюс: Gauge `sub_ipq_len` (из `LLEN` в drain) + алерт на >50% потолка;
адаптивный drain (если `LLEN` велик — дренировать в цикле несколькими батчами,
а не ждать следующий тик); выставить для этой логической БД разумную
`maxmemory-policy`, чтобы вспомогательная очередь не вытесняла rate-limit.

---

## L6 🟠 Средний — `/metrics`: монотонный рост `.db` per-PID + блокирующий mmap в event loop, без аутентификации

**Где:** `core/metrics.py:217-232` (`init_multiprocess_dir` **намеренно не чистит**),
`:273-291` (`MultiProcessCollector` читает **все** файлы каталога),
`api/web.py:257-262` и `api/admin_app.py:144-147`
(`async def _metrics()` вызывает синхронный `metrics_response_body()`
**без `to_thread`**). `prometheus_client.multiprocess.mark_process_dead()` в
коде **не вызывается нигде**; очистка stale-файлов делегирована внешнему
systemd-drop-in `metrics.conf`, **которого нет в репозитории**.

**Точный сценарий.** prometheus_client в multiprocess-режиме создаёт mmap-файлы
**по PID**: `counter_<pid>.db`, `gauge_livesum_<pid>.db`, `histogram_<pid>.db`.
Counter-файлы обязаны переживать смерть процесса (иначе счётчики обнулятся) — by
design. Но каждый рестарт/деплой/crash-loop uvicorn-воркеров даёт **новые PID →
новые файлы**, а старые не удаляются. За недели частых деплоев (плюс
`Restart=always` при падениях) в каталоге накапливаются сотни-тысячи файлов.
Каждый `GET /metrics`:
1. `MultiProcessCollector(registry)` **mmap'ит и парсит ВСЕ файлы** каталога;
2. делает это **синхронно внутри корутины** → **блокирует event loop** на
   десятки-сотни мс (растёт линейно с числом файлов);
3. в `sihaweb` это блокирует `/sub` и кабинет; scrape Prometheus начинает
   таймаутиться — **мониторинг слепнет именно тогда, когда он нужнее всего**.

**Усиление (безопасность).** У `/metrics` в `api/web.py` **нет проверки
авторизации**, а в репозитории nginx-правила есть только для `/admin/` и
`/grafana/` (`ansible/roles/nginx/templates/sihavpn-deny-untrusted.conf.j2`) —
для `/metrics` правила нет. Если он доступен извне, получаем:
- **утечку операционных данных**: `sihavpn_payments_amount_rub_total` (выручка),
  число юзеров/устройств/регистраций, конверсии — фактически бизнес-телеметрия;
- **неаутентифицированный amplification-DoS**: дешёвый `GET /metrics` →
  дорогая блокирующая агрегация. Несколько rps достаточно, чтобы «съесть»
  event loop воркера.

**Строгое решение.**
1. Убрать блокировку из loop и закэшировать ответ:
```python
_metrics_cache: tuple[float, bytes, str] | None = None

@app.get("/metrics", include_in_schema=False)
async def _metrics(request: Request):
    if not _metrics_authorized(request):          # allowlist IP scraper'а / basic-auth
        return Response(status_code=404)
    global _metrics_cache
    now = time.monotonic()
    if _metrics_cache and now - _metrics_cache[0] < 5.0:
        return Response(content=_metrics_cache[1], media_type=_metrics_cache[2])
    body, ct = await asyncio.to_thread(metrics.metrics_response_body)  # mmap вне loop
    _metrics_cache = (now, body, ct)
    return Response(content=body, media_type=ct)
```
2. Управлять жизненным циклом файлов: `multiprocess.mark_process_dead(os.getpid())`
   в shutdown воркера + очистка каталога **в master-процессе при старте**
   (не полагаться на внешний drop-in вне git).
3. Закрыть `/metrics` на nginx (allow только scraper) — и добавить это правило
   в ansible-шаблон, чтобы конфигурация была воспроизводимой.
4. Алерт на число файлов в `PROMETHEUS_MULTIPROC_DIR`.

---

## L7 🟠 Средний — Потеря фоновой рассылки (GC задачи) + TOCTOU на флаге `running`

**Где:** `workers/broadcast.py:183-190`. Тот же класс дефекта:
`api/admin/servers.py:220` (`_drain_bg`), `bot/bot.py:3848`.

```python
def start(text, buttons=None):
    if _state["running"]:                 # ← проверка
        return False, "Рассылка уже идёт"
    asyncio.create_task(_run(text, buttons))   # ← ссылка НЕ сохраняется
    return True, "Рассылка запущена"
# _state.update(running=True, ...) происходит ВНУТРИ _run (строка 152), т.е. позже
```

Показательно: в `api/web.py` от этой же проблемы защищаются реестрами
`_PULL_GC_TASKS`/`_TELEMETRY_TASKS` с `add_done_callback` — здесь защиты нет.

**Точный сценарий №1 (потеря задачи → рассылки мертвы до рестарта).**
Рассылка на 50 000 юзеров при `THROTTLE_DELAY=0.05` идёт **≈42 минуты**.
Единственная ссылка на task — локальная переменная внутри `start()`, исчезающая
при возврате. Event loop держит слабую ссылку, поэтому CPython вправе собрать
pending-task сборщиком мусора: в логах появляется
`Task was destroyed but it is pending!`, корутина прерывается на N-м юзере.
Часть юзеров получила сообщение, часть — нет, прогресс в админке замирает. Если
`finally` не отработал — `_state["running"]` остаётся `True` **навсегда**, и
`start()` вечно отвечает «Рассылка уже идёт» → **функция рассылки выключена до
рестарта `sihaadmin`**, без единой ошибки в UI.

**Точный сценарий №2 (двойная рассылка, TOCTOU).** `running` выставляется не в
`start()`, а внутри `_run` — после первого `await`. Два клика «Запустить» в
пределах одного тика loop: обе задачи проходят `if _state["running"]` (там ещё
`False`) → **две параллельные рассылки**. Каждый юзер получает сообщение
дважды; суммарный rate 40 msg/s превышает лимит Telegram (~30/s) → шквал `429`
→ часть ошибок не распознаётся как сетевые → `bump_broadcast_failure` →
**легитимные юзеры помечаются `is_inactive`** и перестают получать уведомления.

**Точный сценарий №3 (лавина на БД при падении прокси).** `_handle_failure`
берёт соединение из пула **до** проверки типа ошибки:
```python
pool = await db.get_pool()
async with pool.acquire() as conn:        # ← acquire ВСЕГДА
    if _is_fatal_telegram_error(err_desc): ...
    elif _is_network_error(err_desc):
        return                             # ← выяснили это уже ПОД коннектом
```
Если прокси упал, все 50 000 отправок неудачны → 50 000 `acquire/release`
подряд, конкурируя за пул с боевым трафиком `/sub` и кабинета — ради того,
чтобы ничего не сделать.

**Строгое решение.**
```python
_task: asyncio.Task | None = None

def start(text, buttons=None):
    global _task
    if _state["running"] or (_task and not _task.done()):
        return False, "Рассылка уже идёт"
    if not (text or "").strip():
        return False, "Пустой текст"
    _state.update(running=True, sent=0, failed=0, started_at=time.time())  # СИНХРОННО
    _task = asyncio.create_task(_run(text, buttons))     # ссылка удержана
    _task.add_done_callback(_on_done)                    # снимет running даже при краше
    return True, "Рассылка запущена"

def _on_done(t: asyncio.Task) -> None:
    _state["running"] = False
    _state["finished_at"] = time.time()
    if not t.cancelled() and t.exception():
        _state["last_error"] = repr(t.exception())[:200]
```
И в `_handle_failure` — проверять `_is_network_error(err_desc)` **до**
`pool.acquire()`. Для долгих рассылок дополнительно: чекпоинт прогресса
(последний обработанный `user_id`) в Redis/БД, чтобы прерванная рассылка
возобновлялась, а не начиналась заново.

---

## L8 🟡 Низкий — Блокирующий файловый лог в event loop + межпроцессная гонка ротации

**Где:** `core/error_log.py:36-55` (запись), `:77-98` (чтение), `:26-33` (ротация).

```python
async def log_error(...):                       # async, но внутри — синхронный I/O
    with _lock:                                  # threading.Lock: только ВНУТРИ процесса
        os.makedirs(LOG_DIR, exist_ok=True)
        _rotate_if_needed()                      # getsize + remove + rename
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
```

Файл `core/logs/errors.jsonl` — **общий для всех процессов**: нескольких
uvicorn-воркеров `sihaweb`, `sihabot`, `sihaadmin`, `sihaworker@1/@2`.
`threading.Lock` их не синхронизирует.

**Сценарий №1 (гонка ротации → потеря архива).** Два процесса одновременно
видят `size > 5 МБ`:
```python
if os.path.exists(BACKUP_FILE): os.remove(BACKUP_FILE)
os.rename(LOG_FILE, BACKUP_FILE)
```
Оба удаляют `.1` и оба делают `rename` → второй перезаписывает только что
созданный архив → **целый архив логов теряется**. Плюс окно, в котором процесс
с уже открытым fd продолжает писать в **unlinked inode** — записи уходят «в
никуда», занимая место на диске до закрытия fd.

**Сценарий №2 (перемешанные записи → тихая потеря ошибок).** Запись в режиме
`"a"` атомарна только для блоков меньше `PIPE_BUF` (4096 байт). Здесь
`message[:1000]` + `details[:3000]` + JSON-обвязка **может превысить 4096** →
строки разных процессов **перемешиваются** → получаются невалидные JSON-строки.
`_read_file` их молча проглатывает (`except Exception: pass`, `:70-71`) → в
админке «Ошибки» этих записей **просто нет**. Диагностика инцидента теряет
данные именно в момент шторма ошибок, когда строки длинные (стектрейсы).

**Сценарий №3 (O(размер файла) на каждый запрос, синхронно в loop).**
`get_recent_errors()` и `count_errors_since()` читают и парсят **оба файла
целиком (до 10 МБ)**, чтобы вернуть 300 записей / посчитать бейдж. Это
синхронный парсинг в корутине → блокировка event loop `sihaadmin` на каждый
рендер дашборда.

**Строгое решение.** Предпочтительно — отказаться от собственного файлового
журнала в пользу journald (процессы уже под systemd; `journalctl -u sihaweb`
решает и ротацию, и межпроцессность), а «Ошибки» в админке читать из journald
или из таблицы БД с индексом по времени. Если файл нужно сохранить:
```python
import fcntl, asyncio, json, os

def _write_line_sync(line: str) -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)   # межпроцессная блокировка
        try:
            _rotate_if_needed_locked()           # ротация ТОЛЬКО под flock
            f.write(line + "\n")
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)

async def log_error(...):
    line = json.dumps(record, ensure_ascii=False)[:3800]   # < PIPE_BUF
    try:
        await asyncio.to_thread(_write_line_sync, line)    # I/O вне event loop
    except Exception as e:
        print(f"[error_log] {e}")
```
Ротацию делать `os.rename` **без предварительного `remove`** (rename атомарно
перезапишет цель), и читать «последние N» с конца файла (`seek` от конца), а не
парсингом всего объёма.

---

## L9 ⚪ Уточнение — Реальный потолок удержания lock-window в `add_device` (корректирует P3)

**Где:** `panel/xray_api.py:58` (`HTTP_TIMEOUT = 3.0`) в связке с
`stores/device_service.py:289-290`.

В Фазе 2 (P3) я описал удержание DB-транзакции и advisory-лока поверх
xray-HTTP как «многосекундное», не посчитав потолок. Уточняю: таймаут **3.0с
задан на каждый запрос**, поэтому окно не бесконечно — но кумулятивно велико:
`add_device` провижнит устройство на **N назначенных серверов** (`assigned_server_ids`,
типично 2–5), на каждый — несколько вызовов (login / add client / чтение
инбаундов), плюс ретраи. Итого при полностью недоступных панелях:
**N(5) × ~3 вызова × 3с ≈ 45 секунд** удержания транзакции, advisory-лока на
юзера и коннекта PgBouncer.

**Вывод:** приоритет P3 подтверждается, но формулировка «секунды» заменяется на
«до десятков секунд при деградации панелей». Быстрая страховка **до** большого
рефакторинга (разделения DB-tx и HTTP) — общий бюджет времени на секцию
провижна, как уже сделано для провижна нод (`NODE_PROVISION_TIMEOUT`):

```python
async with conn.transaction():
    await db.lock_user(conn, user_id)
    ...
    async with asyncio.timeout(config.DEVICE_PROVISION_BUDGET_SEC):   # напр. 12с
        await _provision_on_panels(...)      # упали в бюджет → откат + xray_retry
```
Так worst-case lock-window становится предсказуемым, а недопровиженные серверы
доводит существующая retry-mesh (`xray_pending_ops` → `xray_retry.drain`).

---

## Приоритизация внедрения (предлагаемый порядок)

Порядок учитывает «цена фикса ÷ предотвращённый ущерб». Первые пять пунктов —
маленькие точечные диффы с непропорционально большим эффектом.

1. **S1** (XFF-спуфинг) — быстрый фикс `core/utils.py`, максимальный эффект на
   безопасность (rate-limit/антифрод/аудит).
2. **L1 + L2** (атомарная запись конфигов `os.replace`+`fsync` + не обнулять
   `_settings` на битом JSON) — ~30 строк, закрывает **тихую деградацию
   биллинга и маршрутизации**, которую не видно ни в UI, ни в алертах.
3. **P1** (bcrypt в threadpool) — небольшой diff, снимает риск мини-DoS и
   latency-спайков логина.
4. **L3 + L4** (задержка на каждой итерации reconnect-loop + `socket_timeout`
   у pubsub-клиента) — по несколько строк в 3 местах; предотвращают
   самоподдерживающийся каскадный отказ и split-brain конфигурации.
5. **L5** (`LPUSH` + `LTRIM` для `sub:ipq` + метрика `LLEN`) — буквально две
   строки; убирает путь «падение воркера → OOM Redis → rate-limit fail-open».
6. **S11** (гонка N-HWID) — точечный `FOR UPDATE`/advisory-lock, закрывает обход
   платного лимита шаринга (persisted-эффект).
7. **L6** (`/metrics`: `to_thread` + кэш 5с + auth/allowlist + `mark_process_dead`)
   — снимает неаутентифицированный amplification-DoS и утечку бизнес-метрик.
8. **L7** (удержание ссылки на task рассылки + `running=True` синхронно в
   `start()`) — возвращает надёжность рассылок и убирает двойную отправку.
9. **S4 + S5** (срок admin-cookie + `esc('`) + nonce-CSP) — усиление админ-периметра.
10. **P3 + L9** (бюджет времени `asyncio.timeout` вокруг провижна → затем
    полное разделение DB-tx и xray-HTTP) — предсказуемый lock-window.
11. **S2 / S3** (пиннинг TLS панелей / SSH host-key) — при активации SSH-фич.
12. **L8 / S12 / P4 / P5 / S9 / S10 / S6 / S8 / S7** — журнал ошибок в journald,
    defense-in-depth, масштаб и гигиена (S7 после переоценки — «инфо»).
13. **R1-R3** — плановый рефакторинг (`web.py` → роутеры + шаблоны, сверяясь с
    `SERVICE_MAP §7/§13/§14`) и уборка мёртвого кода.

---

_Отчёт основан на статическом read-only анализе кода на момент ревью (три
прохода: базовый → кросс-валидация → низкоуровневый). Динамический прогон
(реальный SQL/интеграционный, нагрузочные тесты, chaos-тесты) не проводился,
поэтому часть находок стоит подтвердить в стейджинге:_
- _S6/S7 — зависят от боевой конфигурации nginx;_
- _L6 — фактическое число файлов в `PROMETHEUS_MULTIPROC_DIR` и доступность
  `/metrics` снаружи;_
- _L3/L4 — воспроизводятся chaos-тестом: `redis-cli CLIENT KILL TYPE pubsub`
  (проверить, уходит ли подписчик в busy-loop) и `iptables -j DROP` на
  established-соединение к Redis (проверить, оживает ли подписчик);_
- _L5 — измерить `LLEN sub:ipq` под реальным профилем нагрузки `/sub`;_
- _L1 — воспроизводится сохранением крупного `routing.json` под параллельным
  потоком запросов `/sub` (cache-miss)._
