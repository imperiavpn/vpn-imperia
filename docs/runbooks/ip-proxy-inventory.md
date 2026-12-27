# Инвентарь IP нод/мастера и прокси — где что живёт + чек-лист при смене ноды

Чтобы при смене IP ноды / удалении / добавлении **не искать по всему серверу**.
Каждый IP ноды, мастера и прокси перечислен здесь с указанием «где править» и
«авто или руками».

---

## 1. Прокси (3proxy на нодах) — `.env`, ОДИН источник истины

**Меняешь прокси в ОДНОМ месте — `PROXY_URL`.** `GEO_FETCH_PROXY` по умолчанию
**падает на `PROXY_URL`** (и в `config.py`, и в `update_geo_files.sh`, который сам
читает `.env`).

| Ключ (`.env`) | Для чего | Правило |
|---|---|---|
| `PROXY_URL` | **Бот** Telegram (bot.py / support_bot.py / форвард алертов) **И** (по фолбэку) загрузка geo | Единственный, что нужно задавать |
| `GEO_FETCH_PROXY` | Загрузка **geo-файлов** (`.dat`) — sihageo-update + гео-фетч в `web.py` | **Опционально.** Пусто → берётся `PROXY_URL`. Задавай ТОЛЬКО если для гео нужен ДРУГОЙ прокси |

- Формат `http://user:pass@<IP>:8888` (3proxy на ноде). Пусто и `PROXY_URL` пуст → напрямую.
- Нода с прокси удалена/сменила IP → правь **только `PROXY_URL`** (Админка → Файлы →
  `.env`), затем `systemctl restart sihabot sihaweb` (sihageo-update подхватит на
  следующем таймере — он читает `.env` сам). `GEO_FETCH_PROXY` держи пустым, если не
  нужен отдельный узел.
- ⚠️ Не указывай сюда IP, которого у тебя уже нет.

## 2. Admin whitelist (`/admin`, `/grafana`) — Ansible, НЕ .env напрямую

Источник истины — **nginx geo-блок** (`geo $sihavpn_access_tier`), файл
`ansible/roles/nginx/templates/sihavpn-access.conf.j2`. Значения берутся из
`.env` (`ADMIN_WHITELIST_IPS`, `ADMIN_WHITELIST_SUBNET`), НО **применяются только
прогоном Ansible**: common-роль читает `.env` → факт `env_admin_whitelist_ips` →
nginx-роль генерит geo-блок → reload.

- **Правка `.env` на сервере сама по себе nginx НЕ меняет** — надо
  `ansible-playbook … -t nginx` (или роль nginx). Бэкенд `ADMIN_WHITELIST_IPS`
  не читает вообще (`_admin_tier` берёт готовый `X-Admin-Tier` от nginx).
- Тиры: `2` = статичный IP (full trust, без 2FA), `1` = подсеть (email-2FA),
  `0` = deny → nginx `return 444` (через ноду это выглядит как **502**: нода видит
  «upstream closed»).
- 🔒 **НИКОГДА не вписывай IP НОД в whitelist.** `real_ip` на мастере отдаёт IP
  ноды у ЛЮБОГО, кто вышел через неё в VPN → такой IP в whitelist = любой
  VPN-юзер получает админку. Whitelist — только твои реальные IP/подсети.
- Админка под СВОИМ VPN: не через whitelist нод, а `sihavpn.site` → **DirectSites**
  в `routing.json` (клиент не тоннелит домен → реальный IP доходит до мастера).
- **Вход из любого места (новый IP)** — не ручная правка whitelist, а **Telegram
  `/unlock`** в VPN-боте (одноразовая ссылка → твой IP временно в whitelist, с TTL).
  Файрвол при этом не снимается. Настройка/использование — `docs/runbooks/admin-ip-unlock.md`
  (`.env` `ADMIN_UNLOCK_*`).

## 3. `real_ip` мастера (доверенные прокси) — АВТО

`/etc/nginx/conf.d/00-real-ip-nodes.conf` (`set_real_ip_from` по IP **активных**
нод). Пересобирается **сам** из `servers` (`stores/master_realip.sync_real_ip_conf`)
при save/delete сервера и кнопкой **Серверы → «real_ip нод»**. Руками не трогать.
Гейт `MASTER_REAL_IP_AUTOSYNC_ENABLED`.

## 4. Ноды — источник истины: таблица `servers.host` (БД)

IP каждой ноды → **Админка → Серверы** (`servers.host`, литеральный IP). От неё
питаются: `real_ip` (авто), edge-таргеты, резолв `/sub`, балансировка. Сменил IP
здесь — п.3 подтянется авто; остальное см. чек-лист ниже.

## 5. Edge-домены / DNS

| Где | Что | Правится |
|---|---|---|
| `business_settings EDGE_MASTER_IPS` | IP **мастера** в A-записях site/sub-доменов | Админка → Файлы |
| `business_settings EDGE_MASTER_ADDR` | **хост** мастера для proxy_pass нод (`stability.sihavpn.site`, не IP) | Админка → Файлы |
| `edge_domains` таргеты (БД) | A-записи пер-домен (ноды+мастер) | Админка → Домены доступа («Заполнить из нод» берёт из `servers`) |
| Cloudflare A-записи | фактический DNS | Админка → Домены доступа → «Пушнуть A-записи» |

## 6. Подписка / роутинг

| Где | Что | Правится |
|---|---|---|
| `business_settings SUB_EXEMPT_IPS` | IP без лимита уникальных IP на `/sub` (анти-шаринг). ⚠️ IP **нод** (`servers.host`) сюда НЕ вписывай — они исключаются из счётчика АВТОМАТИЧЕСКИ (config.py). Только НЕ-нодовые (твой дом/офис/мониторинг) | Админка → Файлы |
| `business_settings SUB_HWID_BYPASS_SECRET` и пр. | — (секреты, не IP) | — |
| `routing.json` | `DirectSites`/`DirectIp`/`ProxySites` (домены/CIDR) | Админка → Файлы |
| `ru_direct.json` | РФ-директ литералы/CIDR для desktop-vanilla | Админка → Файлы |

---

## Чек-лист: нода сменила IP / удалена / добавлена

1. **Админка → Серверы:** сменить `host` / выключить / удалить ноду.
   → `00-real-ip-nodes.conf` пересоберётся авто (или жми «real_ip нод»).
2. **Прокси (если на этой ноде был 3proxy для бота/geo):** Файлы → `.env` →
   поправить `PROXY_URL` и/или `GEO_FETCH_PROXY` на живой узел →
   `systemctl restart sihabot sihaweb`.
3. **Edge-домены:** Домены доступа → убрать старый IP из целей нужных доменов →
   «Пушнуть A-записи»; на снимаемой ноде — «Снять» (edge-блок).
4. **`SUB_EXEMPT_IPS`** (business_settings) — убрать старый IP, если был.
5. **Node-agent** (если меняется набор нод): Токены нод → «Опубликовать» →
   Серверы → «Обновить агент».
6. **Admin whitelist** — нод там быть НЕ должно (см. §2); обычно трогать не нужно.
   Если менял реальные свои IP: правка в `.env` + **прогон Ansible роли nginx**
   (иначе не применится).
7. **routing.json / ru_direct.json** — если нода фигурировала как литерал
   (обычно нет — там домены/гео).

> Правило: IP НОД правится в ОДНОМ месте — **Админка → Серверы** (`servers`), от
> неё идёт авто-распространение (real_ip). Прокси (`PROXY_URL`/`GEO_FETCH_PROXY`)
> и свои админ-IP (Ansible) — отдельные ручные места, перечислены выше.
