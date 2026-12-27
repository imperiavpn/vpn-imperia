# Runbook: edge-домены (серт + прокси на ноды) — деплой и диагностика

Эпик разделения доменов/IP. Фича: публичный домен (сайт / ТГ-апп / подписка)
обслуживается НОДАМИ (roundRobin по multi-A), а каждая нода **проксирует** запрос
обратно на мастер. Если один IP заблокируют — остальные A-записи продолжают
работать; блок самого домена лечится переносом A-записи на мастер.

Два слоя, настраиваются ОТДЕЛЬНО:

| Слой | Что делает | Кто настраивает |
|---|---|---|
| **Нода** | отдельный nginx server-блок `edge-<domain>.conf` (`server_name <domain>` → `proxy_pass https://<мастер>`) + пер-доменный серт `/etc/ssl/edge/<domain>/` | **эта фича** (кнопка «Раскатать» в админке → node-agent `set-edge-site`) |
| **Мастер** | vhost, который отвечает на `Host: <domain>` + серт домена (его читает бэкенд и раздаёт на ноды) | **вручную**, рунбук [`sub-cdn-host.md`](sub-cdn-host.md) |

Маскировка ноды НЕ трогается: edge-блок матчится по SNI ПЕРЕД маскировочным
`default_server` (`server_name _`). Собственный серт ноды `/etc/ssl/private/` НЕ
перезаписывается (edge-серт лежит в отдельном `/etc/ssl/edge/<domain>/`).

> ⚠️ `proxy_pass` ведёт на **стабильный адрес мастера** (`EDGE_MASTER_ADDR`,
> напр. `stability.sihavpn.site`), а НЕ на сам roundRobin-домен — иначе петля
> (домен резолвится и на эту же ноду).

---

## 0. Предусловия (разово, до первой раскатки)

1. **Стабильный домен мастера.** Заведи A-запись `stability.sihavpn.site` →
   **только IP мастера** (НЕ roundRobin). Это `proxy_pass`-цель нод.
2. **Серт домена на мастере** (стратегия «выпуск на мастере + раздача»). Для
   каждого edge-домена certbot выпускает серт НА МАСТЕРЕ. Путь по умолчанию —
   `/etc/letsencrypt/live/<domain>/{fullchain.pem,privkey.pem}`. ⚠️ certbot при
   пересоздании добавляет суффикс (`sihavpn.site-0001`) — тогда задай его в
   карточке домена (поле «путь серта на мастере», см. §3).
3. **Vhost на мастере**, отвечающий на `Host: <domain>` (+ серт для SNI
   `stability.sihavpn.site` на TLS-листенере мастера). Для подписки
   (`sub`/`cdn`) — рунбук [`sub-cdn-host.md`](sub-cdn-host.md). Для `site` мастер
   уже обслуживает приложение; добавь server-блок на имя домена и серт
   `stability.sihavpn.site`. `proxy_ssl_verify` у нод выключен (дефолт nginx) →
   несовпадение серта на мастере node-леги не рвёт; мастер маршрутизирует по
   `Host`.
4. **SSH-оркестрация включена:** `NODE_SSH_ENABLED=true` (business_settings; см.
   §4). Без неё раскатка — no-op.
5. **node-agent на нодах обновлён** до версии с глаголом `set-edge-site` (§3.2).

---

## 1. Что деплоим

Коммиты: ядро `9dc2d13` (nginx-блок + node-agent `set-edge-site`) + glue `348e7a5`
(кнопка «Раскатать» + оркестрация + колонка `master_cert_dir`).

Затрагивает ДВЕ части монорепы (два чекаута на проде):

- **Бэкенд** (`siha-billing/`, чекаут `/opt/vpn_billing/backend`): `stores/edge_proxy.py`,
  `stores/node_orchestrator.py` (`push_edge_site`), `api/admin/edge_domains.py`
  (эндпоинт `/deploy`), `core/config.py` (`EDGE_MASTER_ADDR`/`EDGE_CERT_MASTER_TMPL`),
  `scripts/migrate.py` (колонка `master_cert_dir`), фронт.
- **node-agent** (`appaz-vpn/`, чекаут раздачи `/opt/vpn_billing/appaz-deploy`):
  `deploy/node-agent.sh` — новый глагол `set-edge-site`.

---

## 2. Деплой бэкенда (`/opt/vpn_billing/backend`)

Штатный безопасный путь — `scripts/ops/deploy.sh` (git fetch/checkout →
`pip` только если менялся requirements → `sudo systemctl start sihamigrate`
(добавит колонку `master_cert_dir`) → daemon-reload + рестарт `sihaweb sihabot
sihaadmin sihaworker@1 sihaworker@2 sihasupport` → health-check с автооткатом →
тег `prod-ok-*`).

```bash
cd /opt/vpn_billing/backend/siha-billing/scripts/ops
sudo ./deploy.sh origin/claude/new-session-jdhh09
# или, если прод уже на этой ветке и настроен upstream:  sudo ./deploy.sh
```

Если дерево «грязное» (deploy.sh откажется) — это чаще всего gitignored
`.env`/`business_settings.json`/`routing.json` (их deploy.sh НЕ трогает). Проверь,
что грязь — только они: `git -C /opt/vpn_billing/backend status --porcelain`.

**Ручной эквивалент** (если не используешь deploy.sh):
```bash
cd /opt/vpn_billing/backend
git fetch origin && git checkout origin/claude/new-session-jdhh09
sudo systemctl start sihamigrate.service          # миграция (колонка master_cert_dir)
journalctl -u sihamigrate --since "1 min ago" --no-pager | tail -20   # убедись: без ошибок
sudo systemctl daemon-reload
sudo systemctl restart sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2 sihasupport
# НЕ рестартим sihanotify-balance (one-shot таймер → рестарт разошлёт уведомления)
for i in 1 2 3 4 5; do curl -fsS http://127.0.0.1:8000/health/ready && break; sleep 3; done
```

Проверка версии на проде — виджет в Админка → **Система**, либо
`GET /admin/api/system/version`.

---

## 3. Деплой node-agent (глагол `set-edge-site`)

`set-edge-site` живёт в `appaz-vpn/deploy/node-agent.sh`. node-agent.sh **НЕ**
хеш-защищён (в отличие от `deploy.sh`) — пересчёт sha256 НЕ нужен. Доставка на
ноды — через мастер-раздачу.

### 3.1. Обновить чекаут раздачи на мастере
```bash
cd /opt/vpn_billing/appaz-deploy
git fetch origin && git checkout origin/claude/new-session-jdhh09
```

### 3.2. Переупаковать тарбол и разослать на ВСЕ живые ноды
```bash
cd /opt/vpn_billing/appaz-deploy
# (а) переупаковать раздачу (иначе ноды тянут старый тарбол). Твой боевой цикл по токенам:
for T in <ТОКЕН1> <ТОКЕН2> <ТОКЕН3>; do \
  REPO_DIR=/opt/vpn_billing/appaz-deploy PULL=0 \
  PUBLISH_DIR=/var/www/appaz-deploy/$T \
  BASE_URL=https://sihavpn.site/appaz-deploy/$T \
  bash appaz-vpn/deploy/master/publish.sh; done
#     (или одной кнопкой «Опубликовать» в Админка → Токены нод — это ТОЛЬКО переупаковка)
# (б) разослать свежий node-agent на УЖЕ поднятые ноды (читает /etc/appaz/nodes.list):
bash appaz-vpn/deploy/master/update-agent-all.sh
#     точечно:  ONLY=nl1,de2 bash appaz-vpn/deploy/master/update-agent-all.sh
```

> Кнопка «Опубликовать» (2.2) переупаковывает тарбол для НОВЫХ нод, но НЕ рассылает
> на уже работающие — для них нужен `update-agent-all.sh`.

### 3.3. Проверить, что глагол доехал (на ноде)
```bash
grep -c 'set-edge-site)' /opt/vpn-billing/appaz-vpn/deploy/node-agent.sh   # → 1
```

---

## 4. Настройка (business_settings, hot-reload)

Правится в Админка → Файлы → `business_settings.json` (без деплоя), либо в файле
`/opt/vpn_billing/backend/siha-billing/business_settings.json`.

| Ключ | Значение | Зачем |
|---|---|---|
| `EDGE_MASTER_ADDR` | `stability.sihavpn.site` | стабильный адрес мастера для `proxy_pass` (обязателен для раскатки) |
| `NODE_SSH_ENABLED` | `true` | без него раскатка — no-op |
| `EDGE_CERT_MASTER_TMPL` | `/etc/letsencrypt/live/{domain}` (дефолт) | глобальный шаблон пути серта на мастере |
| `EDGE_MASTER_IPS` | `138.16.179.223` (через запятую) | публичные IP мастера → в A-записи site/tg_app при «Заполнить из нод». Купил новый IP — впиши сюда. |

Пер-домен путь серта (важнее шаблона) — поле **«путь серта на мастере»**
(`master_cert_dir`) в карточке домена. Для `sihavpn.site` с суффиксом certbot:
`/etc/letsencrypt/live/sihavpn.site-0001`.

---

## 5. Рабочий цикл в админке (Домены доступа)

1. **Создать домен:** имя (`sihavpn.site`), назначение (`site`/`tg_app`/`sub`/`cdn`),
   DNS-провайдер (`cloudflare`/`selectel`/`manual`), при необходимости
   `master_cert_dir`.
2. **Добавить цели (A-записи):** вручную (поле IP + ноду/мастер → «+IP»), **или
   одной кнопкой «Заполнить из нод»** («пустить через ноды») — по назначению:
   - `site` → все включённые ноды (**вкл.** origin) + IP мастера (`EDGE_MASTER_IPS`);
   - `tg_app` / `sub` → включённые ноды **без** origin + IP мастера;
   - `cdn` → **только** origin-ноды (мастер не добавляем; CNAME на CF — отдельно).

   ADD идемпотентный — существующее не трогает, лишнее снимаешь вручную (✗); для 80
   нод это один клик. Ноды с host-доменом (не IP) пропускаются (добавь вручную).
   Нельзя снять последнюю цель (анти-локаут). «Желаемые A-записи» в карточке — для
   Selectel/manual вбиваешь руками; для Cloudflare — **автопуш** (§5.1).
3. **Тарифные галочки** (только `sub`/`cdn`): через какой домен слать `/sub` для
   каких тарифов (пусто = всем).
4. **Dry-run:** кнопка «Раскатать (dry-run)» — ноды только показывают, что изменят
   (`changed`/`dry_run`), ничего не пишут. **Делай всегда первым.**
5. **Живьём:** «Раскатать живьём» — пишет серт+блок, `nginx -t` + авто-откат при
   провале. Мастер (цель без `server_id`) пропускается с заметкой — он настраивается
   отдельно (§0.3).
6. **Снять:** «Снять» (`remove`) — удаляет блок+серт на нодах, `nginx reload`.

Раскатка идёт **только на НОДЫ** (цели с `server_id`); требует `EDGE_MASTER_ADDR`
и читаемый серт мастера.

---

## 5.1. A-записи: Cloudflare (автопуш) / Selectel (вручную)

Домен указывает A-записями на несколько IP (ноды + мастер) → roundRobin, блок
одного IP не роняет доступ. Для `dns_provider='cloudflare'` эти A-записи
**пушатся из админки**; у Selectel API нет — вбиваешь руками (карточка показывает
«желаемые A-записи»).

**Разово — CF API-токен в credstore (нужен ТОЛЬКО sihaadmin):**
```bash
# 1. Создай токен: dash.cloudflare.com → My Profile → API Tokens → Create Token →
#    «Edit zone DNS» → Zone Resources: только нужные зоны (siha.one, sihavpn.site…).
#    Права: Zone.DNS Edit + Zone.Read.
# 2. Зашифровать в credstore (перезаписывает ТОЛЬКО файл этого секрета):
echo -n 'CF_ТОКЕН' | sudo systemd-creds encrypt --name=CF_API_TOKEN - /etc/credstore.encrypted/CF_API_TOKEN
sudo ls -la /etc/credstore.encrypted/           # старые ключи целы
# 3. Подключить ТОЛЬКО к sihaadmin (пуш идёт из админ-эндпоинта):
sudo systemctl edit sihaadmin.service
#   [Service]
#   LoadCredentialEncrypted=CF_API_TOKEN:/etc/credstore.encrypted/CF_API_TOKEN
sudo systemctl daemon-reload && sudo systemctl restart sihaadmin
```
⚠️ Egress: бэкенду нужен доступ на `api.cloudflare.com`. Токен **не** в .env и
**не** в админке (как все секреты).

**Пуш (кнопки в карточке CF-домена):**
1. **Dry-run** — показывает план: `Создать / Обновить / Удалить / Без изменений`
   по IP. Запись в CF НЕ идёт. Делай первым.
2. **Пушнуть A-записи** — приводит зону к целям реестра: создаёт недостающие A,
   удаляет лишние, чинит `proxied`. План считает та же чистая `reconcile_a_records`.

`proxied` — из карточки домена. Для roundRobin по IP нод держи **DNS-only**
(`proxied=off`, серый облачок): иначе CF встанет прокси и спрячет IP нод, а
edge-блок ноды (SNI) не отработает. Каждый пуш — в `audit_log`
(`edge_domain.dns_push`).

**CNAME вместо A (для cdn-домена на внешний CDN).** Если в карточке задать
**«CNAME-цель»** (напр. cdn-домен фронтит внешний CDN → указывает на его edge-
хост), CF-пуш ведёт **один CNAME** на эту цель, а A-записи сносит (CNAME и A
несовместимы на одном имени). Кнопка тогда — «Пушнуть CNAME». Очистил поле →
следующий A-пуш уберёт CNAME и вернёт A-записи. Решение — чистая
`cloudflare.reconcile_cname` (тест=бой).

---

## 5.2. Round-robin хоста /sub по тарифу (sub-домены)

Галочки тарифов на sub-домене не только «показывают, через какой домен слать
подписку» — они и **раздают хост `/sub` round-robin**. Если тарифу доступны ≥2
sub-домена, ссылки подписки его устройств распределяются по этим доменам (все
они проксируют на мастер → «round-robin на мастере»); 1 домен → все на него;
0 → легаси (`cdn_fronts.role_sub` → мастер).

- Выбор **sticky по устройству** (`devices.sub_edge_domain_id`): устройство
  держится своего домена, пока он доступен тарифу; «Обновить ключ» сбрасывает
  привязку (перераздача). Чистая `edge_domains.pick_sub_domain` (тест=бой),
  выборка — `sub_domains_for_plan` (один запрос, под нагрузку).
- **Приоритет** у реестра edge-доменов над `cdn_fronts.role_sub`
  (`device_service._resolve_sub_front_domain`): есть sub-домены тарифа → берём их;
  нет → прежний путь (ничего не ломается).
- **Условия активности:** работает только при `SUB_HOST_CDN_ENABLED=true` (общий
  гейт нового пути /sub) И `SUB_EDGE_DOMAINS_ENABLED=true` (hot, деф. True —
  kill-switch: False = всегда легаси). Пока `SUB_HOST_CDN_ENABLED` выключен,
  ссылки как раньше (`/sub` на мастере) — реестр на выдачу не влияет.

Проверка: несколько устройств одного тарифа с 2 sub-доменами → у них в ЛК/боте
ссылки на РАЗНЫХ доменах; `SELECT sub_edge_domain_id, COUNT(*) FROM devices
GROUP BY 1` показывает распределение.

### ⚠️ Анти-блок — на стороне CF, НЕ per-device (инвариант)

Домен в **уже выданной** ссылке зашит у клиента в приложении → сменить его для
устройства нельзя без «Обновить ключ» (ротация device_id). Значит:

- **Per-device round-robin по доменам = только распределение НАГРУЗКИ**, не защита
  от блокировок.
- **Защита от блокировок — на CF:** у каждого sub-домена держи **несколько
  A-записей** (ноды + мастер — «Заполнить из нод» + CF-пуш) → DNS-round-robin, IP-блок
  одного не роняет домен. Если заблокировали **IP** домена — переназначь его
  A-запись(и) на **мастер** (CF-пуш с целями = только мастер): домен в ссылке НЕ
  меняется → клиенты оживают **без ротации ключа**.
- Единственный кейс, где без «Обновить ключ» не обойтись — блок самого **имени**
  домена. Распределение устройств по нескольким доменам держит blast-radius этого
  кейса малым (затронута лишь доля клиентов). Поэтому sub-домены — на CF и
  труднопредсказуемые.

---

## 6. Диагностика (по слоям)

### 6.1. Бэкенд / эндпоинт раскатки
```bash
journalctl -u sihaadmin --since "5 min ago" --no-pager | grep -iE 'edge|set-edge|push_edge' | tail -40
# частые ошибки от /deploy:
#  «Не задан EDGE_MASTER_ADDR»      → §4
#  «Серт мастера не прочитан (…)»   → §6.2 (путь/права/суффикс -0001)
#  «Нет целевых НОД»                → добавь IP ноды в цели (не только мастер)
```

### 6.2. Серт на мастере (бэкенд читает его локально)
```bash
# что бэкенд пытается прочитать (подставь свой суффикс!):
ls -l /etc/letsencrypt/live/sihavpn.site-0001/{fullchain.pem,privkey.pem}
# если путь иной — задай master_cert_dir в карточке домена (§4).
# выпустить серт на мастере (пример webroot; свой способ — как настроен certbot):
sudo certbot certonly --nginx -d sihavpn.site
sudo certbot certificates | grep -A3 sihavpn.site     # покажет реальный путь (с суффиксом)
```
Бэкенд (`sihaadmin`) должен иметь права на чтение `privkey.pem` (обычно root —
юниты сейчас от root, см. корневой CLAUDE.md).

### 6.3. SSH до ноды
```bash
journalctl -u sihaadmin --since "5 min ago" --no-pager | grep -iE 'node_ssh|ssh|PermissionDenied' | tail
# на ноде — доехал ли глагол и что он писал:
grep -c 'set-edge-site)' /opt/vpn-billing/appaz-vpn/deploy/node-agent.sh   # → 1
tail -50 /var/log/appaz-node-agent.log 2>/dev/null | grep set-edge-site    # audit-лог агента
```

### 6.4. На НОДЕ — nginx-блок и серт
```bash
cat /etc/nginx/conf.d/edge-sihavpn.site.conf          # есть ли, верный ли proxy_pass/Host
ls -l /etc/ssl/edge/sihavpn.site/{cert.crt,private.key}
sudo nginx -t                                          # синтаксис + серты
# маскировка цела? default_server на месте:
grep -rn 'default_server' /etc/nginx/sites-enabled/appaz
```

### 6.5. Сквозная проверка (с любой машины)
```bash
NODE_IP=<IP-ноды>; DOMAIN=sihavpn.site
# бьём В НОДУ, но с SNI/Host домена — нода должна отдать ответ мастера:
curl -sS -o /dev/null -w '%{http_code}\n' --resolve "$DOMAIN:443:$NODE_IP" "https://$DOMAIN/"
# для подписочного домена (purpose=sub/cdn) — путь /<SUB_PATH>/<device_id>:
curl -sS -I --resolve "$DOMAIN:443:$NODE_IP" "https://$DOMAIN/<SUB_PATH>/<device_id>"
# TLS-серт, который реально отдаёт нода на этот SNI:
echo | openssl s_client -connect "$NODE_IP:443" -servername "$DOMAIN" 2>/dev/null | openssl x509 -noout -subject -dates
```
502/504 от ноды → мастер не отвечает на `Host:$DOMAIN` (§0.3 / `sub-cdn-host.md`).
Отдаётся маскировочный сайт вместо прокси → SNI-матч не сработал (проверь
`server_name` в edge-блоке, `nginx -t`, перекрытие портов).

### 6.6. CF-пуш A-записей (§5.1)
```bash
journalctl -u sihaadmin --since "5 min ago" --no-pager | grep -iE "cf push|cloudflare" | tail
# частые ошибки в алерте:
#  «CF_API_TOKEN не задан»        → §5.1 (секрет в credstore + LoadCredentialEncrypted в sihaadmin)
#  «CF auth 401/403»              → токен без Zone.DNS Edit / не на ту зону
#  «CF-зона … не найдена»         → у токена нет доступа к зоне домена
#  «сеть CF: …»                   → нет egress на api.cloudflare.com
# что реально в зоне сейчас (с хоста, где есть токен):
curl -s -H "Authorization: Bearer $CF_API_TOKEN" \
  "https://api.cloudflare.com/client/v4/zones?name=siha.one" | jq '.result[].id'
```

- **Код бэкенда:** `sudo /opt/vpn_billing/backend/siha-billing/scripts/ops/rollback.sh`
  (на точку из `.deploy/rollback_point`; `--list` — показать точки). Миграция
  аддитивна (`ADD COLUMN IF NOT EXISTS`) — откат схемы не нужен.
- **Edge-блок на ноде:** кнопка «Снять» в карточке домена (или node-agent
  `set-edge-site remove`). Снимает только edge-блок+серт, маскировку/каналы ноды
  не трогает.
- **Мгновенный kill-switch раскатки:** `NODE_SSH_ENABLED=false` (hot) — новые
  раскатки перестают доходить до нод; уже стоящие блоки остаются (снимать —
  кнопкой «Снять»).

---

## 8. Карта «что где живёт»

| Что | Где |
|---|---|
| Реестр доменов/целей/тарифов | таблицы `edge_domains`/`edge_domain_targets`/`edge_domain_plans` |
| Чистая валидация/анти-локаут/A-записи | `siha-billing/stores/edge_domains.py` |
| Текст nginx-блока + пути серта | `siha-billing/stores/edge_proxy.py` |
| Оркестрация SSH | `siha-billing/stores/node_orchestrator.py::push_edge_site` |
| HTTP-эндпоинты + чтение серта мастера | `siha-billing/api/admin/edge_domains.py` |
| Запись на ноду | `appaz-vpn/deploy/node-agent.sh` → `set-edge-site` |
| CF-автопуш A-записей (2.4-CF) | `siha-billing/core/cloudflare.py` + `/admin/api/edge-domain/dns-push` |
| Конфиг-ключи | `EDGE_MASTER_ADDR`, `EDGE_CERT_MASTER_TMPL`, `NODE_SSH_ENABLED`, `SUB_PATH`, `CF_API_TOKEN` (credstore) |
| Серт на ноде | `/etc/ssl/edge/<domain>/{cert.crt,private.key}` (отдельно от `/etc/ssl/private`) |
| nginx-блок на ноде | `/etc/nginx/conf.d/edge-<domain>.conf` |
| Мастер-сторона (vhost+серт) | рунбук [`sub-cdn-host.md`](sub-cdn-host.md) |

Офлайн-тесты: `appaz-vpn/deploy/tests/test-set-edge-site.sh` (node-agent),
`siha-billing/tests/test_edge_proxy.py` / `test_edge_domains.py` (чистая логика).
