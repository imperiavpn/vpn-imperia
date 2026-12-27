# Unix-сокеты (nginx↔xray) + fast-путь origin→exit (Vision/DNAT)

Две независимые операции на боевых нодах. **Прод, платящие юзеры** — каждый шаг
с бэкапом, окном низкой нагрузки и TG-нотификацией. Тестирует и раскатывает
человек (у скриптов нет доступа к VPS).

- **Часть 1 — unix-сокеты.** Локальные хопы `nginx → xray` (127.0.0.1:PORT)
  переводятся на unix-сокеты `/run/xray/*.sock`. Скрипт:
  `deploy/migrate-unix-sockets.sh`.
- **Часть 2 — fast-путь.** Тоннель origin→exit переводится с VLESS+WS+TLS на
  VLESS+TCP+TLS+`flow=xtls-rprx-vision`; на exit-ноде трафик от IP origin
  заворачивается DNAT'ом с :443 на xray-инбаунд :10443 **в обход nginx**.
  Скрипт (только DNAT/ufw): `deploy/enable-exit-relay.sh`; сам Vision-инбаунд и
  origin-аутбаунд правятся руками в панели 3x-ui.

Части не зависят друг от друга — можно катать по отдельности и в любом порядке.
Обе меняют `listen`/инбаунды, что у 3x-ui = **полный рестарт xray-core** → все
каналы ноды кратко (секунды) падают ВМЕСТЕ. Если делаешь обе на одной exit-ноде
— объединяй в одно окно.

---

## Часть 1 — перевод локальных хопов на unix-сокеты

### Каналы (join-ключ — номер порта)
| Порт | Канал | Сокет |
|---|---|---|
| 10000 | КАНАЛ 1 VLESS+WS `/api/render/stream` | `/run/xray/ws1.sock` |
| 10005 | КАНАЛ 2 VLESS+WS `/ws-vpn-2` | `/run/xray/ws2.sock` |
| 2053  | КАНАЛ 3 VLESS+gRPC `/chri-grpc` | `/run/xray/grpc.sock` |
| 10006 | КАНАЛ 4 VLESS+xHTTP `/api/sync/state/` | `/run/xray/xhttp.sock` |
| BRIDGE_PORT (напр. 8003) | origin `from-cdn` (xHTTP) | `/run/xray/bridge.sock` |

Reality/Hysteria на `:443` — **не трогаются** (их портов нет в списке). Панель
3x-ui за nginx (`https://127.0.0.1:PANEL`) — **не трогается** (её Go-веб-сервер
умеет только TCP, не xray-core).

### Что делает `migrate-unix-sockets.sh`
1. Ставит `/run/xray` + systemd drop-in `RuntimeDirectory=xray` (переживает
   reboot — `/run` это tmpfs) **до** смены listen.
2. Меняет `listen` инбаундов: в БД 3x-ui (`/etc/x-ui/x-ui.db`, `UPDATE inbounds
   SET listen='/run/xray/…sock,0666' WHERE port=…`) и/или в standalone
   `/usr/local/etc/xray/config.json` (jq). Один бэкап на бэкенд.
3. **ОДИН** рестарт xray-core (`x-ui` и/или `xray`).
4. **Сверяет, что сокеты поднялись** (`ss -xl`); если нет — **автооткат**
   `listen` на 127.0.0.1 + рестарт (юзеры не остаются без VPN).
5. Правит nginx (находит файлы с `127.0.0.1:PORT`, целит на `unix:…sock`),
   `nginx -t` + reload, откат из `.bak` при провале.

Идемпотентно; `--dry-run` показывает план; `--revert` возвращает на TCP.

### Пилот (обязателен) — начни с одной ноды, КАНАЛ наименьшего риска
> Пилот сужаем до КАНАЛА 2 (`/ws-vpn-2`, «бэкап») флагом **`--only=10005`**: на
> сокет уедет только этот инбаунд, остальные 3 останутся на TCP. Рестарт
> xray-core всё равно кратко мигнёт всеми каналами (неизбежно), но при сбое
> сокета пострадает только КАНАЛ 2, а не все четыре.

1. **Read-only проверка БД панели.** Скрипт сам определит тип (SQLite/PostgreSQL)
   из `install-result.env`; убедись, что колонка `listen` на месте:
   ```bash
   grep XUI_DB_TYPE /etc/x-ui/install-result.env      # sqlite | postgres
   # SQLite:
   sqlite3 /etc/x-ui/x-ui.db "PRAGMA table_info(inbounds);"
   # PostgreSQL (XUI_DB_TYPE=postgres):
   sudo -u postgres psql -d xui -tAF'|' -c "SELECT id,port,listen,remark FROM inbounds ORDER BY port;"
   ```
2. **Бэкап** (SQLite — файл БД; PostgreSQL — дамп таблицы `inbounds`):
   ```bash
   # SQLite:
   cp -a /etc/x-ui/x-ui.db /root/x-ui.db.pre-sockets
   # PostgreSQL:
   sudo -u postgres pg_dump -d xui -t inbounds > /root/inbounds.pre-sockets.sql
   ```
3. **Сухой прогон** — посмотреть, что будет (только КАНАЛ 2):
   ```bash
   bash deploy/migrate-unix-sockets.sh --only=10005 --dry-run
   ```
4. **Окно + TG-нотиф** (все каналы ноды мигнут на секунды), затем применить:
   ```bash
   bash deploy/migrate-unix-sockets.sh --only=10005
   ```
5. **Сокеты слушают?**
   ```bash
   ss -xlp | grep -E '/run/xray/'
   ```
6. **End-to-end реальным клиентом** — не только «подключается», а **данные
   ходят** (открой сайт/видео через каждый мигрированный канал).
7. **Тест reboot** (главное для tmpfs `/run`): `reboot`, после подъёма снова
   `ss -xlp | grep /run/xray` + клиент. Если каналы поднялись — RuntimeDirectory
   отработал.
8. Пожить **24–48 ч** под нагрузкой, смотреть `journalctl -u nginx -u x-ui`.

**Откат** в любой момент (для пилота — с тем же `--only`):
```bash
bash deploy/migrate-unix-sockets.sh --revert --only=10005   # сокет → 127.0.0.1 + рестарт + nginx
```

### Раскатка по флоту (после отжившего пилота)
Убедившись на пилоте, домигрируй остальные каналы ноды **без** `--only` (все
разом, один рестарт), затем следующая нода. **Запускай через `nohup`** — рестарт
xray-core может оборвать SSH, а `nohup` не даст прогону умереть посередине (тогда
listen сменится, а nginx — нет, и каналы лягут):
```bash
nohup bash /root/migrate-unix-sockets.sh >/root/migrate.log 2>&1 </dev/null &
tail -f /root/migrate.log          # Ctrl-C выходит из tail, скрипт живёт
# если SSH оборвался: переподключись и  cat /root/migrate.log  (ждём «Готово»)
```
**Если прогон всё же оборвался** (в логе нет «Готово», nginx на TCP, а xray на
сокете → 502): доведи nginx до состояния БД без рестарта xray —
```bash
bash /root/migrate-unix-sockets.sh --sync-nginx
```
По одной ноде за раз, в окно низкой нагрузки, с TG-нотиф. После каждой —
`node-doctor.sh` + ручной клиент + reboot-тест. Bridge-ноды независимы от exit-нод.

### Origin (bridge): `from-cdn` → сокет
Origin-нода (CDN-мост) держит один локальный хоп: nginx → xray `from-cdn`
(3x-ui-инбаунд, обычно порт **8003**, `listen 127.0.0.1`). Скрипт **сам детектит**
его в БД 3x-ui по `remark LIKE '%from-cdn%'` (порт не из карты SOCK → сокет
`bridge.sock`). ⚠️ Легаси-standalone-мост, если остался
(`/usr/local/etc/xray/config.json`, tag `from-yandex-cdn`, `xray.service` **inactive**),
скрипт **не трогает** — сверь, что 8003 держит именно `x-ui` (`ss -tlnp | grep :8003`
→ pid под x-ui). Прогон — обычно один канал:
```bash
bash deploy/migrate-unix-sockets.sh --only=8003 --dry-run   # сверить (порт свой)
bash deploy/migrate-unix-sockets.sh --only=8003             # применить
ss -xlp | grep bridge.sock                                  # сокет поднялся?
```
Рестарт x-ui на origin мигнёт только bypass-тоннель (клиентских каналов на мосту
нет). Reboot-тест обязателен (tmpfs). Откат: `--revert --only=8003`. Если на ноде
скрипт **старой версии** (не детектит from-cdn в БД) — сделай тем же приёмом
вручную, см. §«Добавление НОВОГО канала» (sockname = `bridge`).

---

## Добавление НОВОГО канала на unix-сокете (на будущее)

После миграции существующие каналы уже на сокетах, но **новый** инбаунд,
созданный в панели 3x-ui, по умолчанию слушает TCP (`127.0.0.1:PORT`). Чтобы
посадить его на сокет — тот же приём, что делает `migrate-unix-sockets.sh`, но
вручную (скрипт знает только 4 штатных порта `10000/10005/2053/10006`; новый
канал — на новом порту, поэтому руками).

**Действует и для SQLite, и для PostgreSQL** — отличается только команда к БД
(тип: `grep XUI_DB_TYPE /etc/x-ui/install-result.env`). ⚠️ шаг 2 рестартит
xray-core → все каналы ноды кратко мигнут (окно + TG-нотиф).

1. **Создай инбаунд в 3x-ui** как обычно: Listen IP `127.0.0.1`, новый `PORT`,
   протокол (WS/gRPC/xHTTP — тот, что проксируется через nginx). Убедись, что
   поднялся (`ss -tlnp | grep :PORT`).
2. **Посади его listen на сокет в БД** (поле Listen в форме панели может не
   принять не-IP — правим БД напрямую) + рестарт x-ui. `<имя>` — короткое
   уникальное (напр. `ws3`), суффикс **`,0666`** обязателен:
   ```bash
   # PostgreSQL:
   sudo -u postgres psql -d xui -c "UPDATE inbounds SET listen='/run/xray/<имя>.sock,0666' WHERE port=<PORT>;"
   # SQLite:
   sqlite3 /etc/x-ui/x-ui.db "UPDATE inbounds SET listen='/run/xray/<имя>.sock,0666' WHERE port=<PORT>;"
   systemctl restart x-ui
   ```
3. **Проверь сокет:** `ss -xlp | grep /run/xray/<имя>.sock`
4. **Пропиши nginx-локейшн на сокет** (`/etc/nginx/sites-available/appaz`) — со
   всеми заголовками, как у соседних каналов, только upstream — сокет:
   ```nginx
   # WS / xHTTP:  proxy_pass http://unix:/run/xray/<имя>.sock:;   # ':' в конце = пустой URI
   # gRPC:        grpc_pass  grpc://unix:/run/xray/<имя>.sock;
   ```
   Затем: `nginx -t && systemctl reload nginx`
5. **Reboot-безопасность** уже покрыта: `RuntimeDirectory=xray` создаёт
   `/run/xray` при каждом старте x-ui. Ничего дополнительно не нужно.

Проверка сквозняком: реальный клиент на новом канале — данные ходят.
Откат: listen обратно на `127.0.0.1` (шаг 2 наоборот) + `restart x-ui` +
nginx-локейшн обратно на `127.0.0.1:PORT` + `reload`.

> Если новый инбаунд попал на один из 4 штатных портов
> (`10000/10005/2053/10006`) — не правь руками, прогони
> `bash /root/migrate-unix-sockets.sh` (или `--only=<PORT>`): подхватит сам,
> включая nginx.

---

## Часть 2 — fast-путь origin→exit (VLESS+TCP+TLS+Vision через DNAT)

### Почему DNAT, а не отдельный IP (универсально для 1-IP и N-IP нод)
Vision требует сырого TLS и **не может** жить за nginx. Вместо выделения Vision
отдельного публичного IP:443 (доступно только на multi-IP нодах) заворачиваем
трафик **именно от IP origin** DNAT'ом с :443 на локальный xray :10443. Разницы
по скорости с «отдельный IP» **нет** — DNAT это чистая kernel-операция
(netfilter, без userspace-хопа); Vision-инбаунд слушает внутренний :10443 и не
давит на IP-бюджет ноды. Поэтому путь **один и тот же на всех нодах** (и с одним
IP, и с несколькими), без лишних вариантов.

```
Клиент → Yandex CDN → origin nginx :443 → origin xray "from-cdn" (xHTTP packet-up)
   origin outbound "to-exit-nl": VLESS+TCP+TLS flow=xtls-rprx-vision → <exit-домен>:443
   exit PREROUTING: -s <ORIGIN_IP> -d <EXIT_IP> --dport 443 -j DNAT --to <EXIT_IP>:10443
        ├─ от origin → xray "from-origin" :10443 (TLS+Vision, В ОБХОД nginx) → freedom
        └─ прочие   → nginx :443 (сайт + каналы клиентов) — не тронуты
```

### Значения, которые понадобятся
- `<ORIGIN_IP>` — публичный egress-IP origin-ноды. Проверить на origin:
  `curl -s ifconfig.me` (или увидеть на exit через `ss`/`tcpdump`).
- `<EXIT_IP>` — IP, в который резолвится домен exit'а (куда бьёт origin).
  Проверить на origin: `dig +short <exit-домен>` (напр. `nl.appaz.xyz`).
  На multi-IP это IP, на который `bind-nginx-ip.sh` посадил nginx.
- `<UUID>` — тот же, что уже в тоннеле (в origin-аутбаунде `to-exit-nl`).
  Переиспользуем, отдельного клиента не плодим.
- Серт — **существующий** acme.sh-серт ноды `/etc/ssl/private/{cert.crt,
  private.key}` (авто-продление; reloadcmd уже рестартит x-ui → Vision-инбаунд
  подхватит новый серт сам, доп. настроек не нужно).

### Порядок cutover (важен!) A → B → C
DNAT должен быть готов ДО переключения origin на Vision — иначе Vision-пакеты
origin попадут в nginx :443 (он не говорит сырым TLS) и тоннель ляжет.

#### Шаг A — EXIT: создать Vision-инбаунд в 3x-ui (панель, руками)
Панель exit-ноды → **Inbounds → добавить**:
- Protocol **VLESS**; Listen IP `0.0.0.0`; Port **10443**.
- Client → id = `<UUID>` (тот же, что в тоннеле), **Flow = `xtls-rprx-vision`**.
- Transport **tcp (raw)**; Security **TLS**.
- TLS → сертификат **из файла**: `Public Key Path = /etc/ssl/private/cert.crt`,
  `Private Key Path = /etc/ssl/private/private.key`; SNI = `<exit-домен>`;
  ALPN = `h2, http/1.1`.

Сверить итоговый инбаунд (панель → «редактировать» → raw, или в config.json):
```json
{
  "tag": "from-origin", "listen": "0.0.0.0", "port": 10443, "protocol": "vless",
  "settings": { "clients": [ { "id": "<UUID>", "flow": "xtls-rprx-vision" } ], "decryption": "none" },
  "streamSettings": {
    "network": "tcp", "security": "tls",
    "tlsSettings": {
      "serverName": "<exit-домен>", "alpn": ["h2","http/1.1"],
      "certificates": [ { "certificateFile": "/etc/ssl/private/cert.crt", "keyFile": "/etc/ssl/private/private.key" } ]
    }
  },
  "sniffing": { "enabled": true, "destOverride": ["http","tls","quic"] }
}
```
> Сохранение инбаунда = 3x-ui рестартит xray-core → все каналы exit'а мигнут →
> **окно + TG-нотиф**. Egress по умолчанию — freedom (у exit только
> direct+blocked аутбаунды).

> **⚠️ После сохранения СВЕРЬ, что `flow` реально записался у клиента инбаунда.**
> Панель 3x-ui нередко НЕ сохраняет дропдаун Flow с первого раза. Если у клиента
> инбаунда `flow` пуст, а на аутбаунде origin он `xtls-rprx-vision` — тоннель
> встаёт с коварным признаком: **TCP-тест PASS, а HTTP/«Реальная задержка» =
> `EOF`** (после TLS стороны расходятся по протоколу). Проверка (PostgreSQL-панель;
> для SQLite — `sqlite3 /etc/x-ui/x-ui.db "SELECT settings FROM inbounds WHERE port=10443;"`):
> ```bash
> sudo -u postgres psql -d xui -tAc "SELECT settings FROM inbounds WHERE port=10443;" \
>   | grep -o '"flow": *"[^"]*"'
> ```
> Должно вернуть `"flow": "xtls-rprx-vision"`. Пусто → открой клиента в панели,
> выставь Flow, **сохрани и перезапусти панель**, сверь ещё раз.

#### Шаг B — EXIT: включить DNAT + ufw (`enable-exit-relay.sh`)
1. Завести список origin-IP (root:600, вне git):
   ```bash
   install -m 600 -o root -g root /dev/null /etc/appaz/fastpath-origins.conf
   echo '<ORIGIN_IP>   # VDSina-Origin-ru-1' >> /etc/appaz/fastpath-origins.conf
   ```
2. Сухой прогон (проверить, что верно определился `<EXIT_IP>`):
   ```bash
   bash deploy/enable-exit-relay.sh --dry-run
   # при неверном авто-IP: VISION_EXIT_IP=<EXIT_IP> bash deploy/enable-exit-relay.sh --dry-run
   ```
3. Применить:
   ```bash
   bash deploy/enable-exit-relay.sh
   ```
   Скрипт: DNAT `-s <ORIGIN_IP> -d <EXIT_IP> --dport 443 → <EXIT_IP>:10443` в
   `/etc/ufw/before.rules`, `ufw allow from <ORIGIN_IP> to any port 10443`,
   `ufw reload` + зачистка «висящих» старых fast-правил. Предупредит, если никто
   не слушает :10443 (значит Шаг A не сделан).

#### Шаг C — ORIGIN: переключить аутбаунд `to-exit-nl` на Vision (панель)
Панель origin → **Настройки → Xray Configs** (аутбаунды/маршруты живут там, не во
вкладке Inbounds). Найти блок `to-exit-nl`, заменить транспорт WS → TCP+TLS+Vision
(инбаунд `from-cdn` с padding-константами и маршрут `from-cdn → to-exit-nl` —
**не трогать**):
```json
{
  "tag": "to-exit-nl", "protocol": "vless",
  "settings": { "vnext": [ {
    "address": "<exit-домен>", "port": 443,
    "users": [ { "id": "<UUID>", "encryption": "none", "flow": "xtls-rprx-vision" } ]
  } ] },
  "streamSettings": {
    "network": "tcp", "security": "tls",
    "tlsSettings": { "serverName": "<exit-домен>", "alpn": ["h2","http/1.1"], "allowInsecure": false, "fingerprint": "chrome" }
  }
}
```
Было (удаляем): `"network": "ws"` + `"wsSettings": { "path": "…", "host": "…" }`.
Сохранение = рестарт origin-xray (origin обслуживает только мост → мигнёт лишь
bypass-тоннель).

### Проверка (сквозняк)
На реальном bypass-клиенте: трафик через CDN идёт, данные ходят. На exit:
```bash
ss -tnp | grep :10443            # есть соединение от <ORIGIN_IP>
journalctl -u x-ui --since '2 min ago' | tail   # без ошибок TLS/Vision
```
До успешной проверки **bridge-UUID на КАНАЛЕ 1 (WS) exit'а НЕ удалять** — это путь
отката. После проверки — опц. убрать bridge-UUID из КАНАЛА 1.

### Troubleshooting: живой TCP, но данные не идут (`EOF`)
Симптом: тест аутбаунда `to-exit-nl` — **TCP PASS**, но **HTTP/«Реальная задержка» =
`EOF`**; обход не работает. Транспорт (TCP+TLS до :443) жив — ломается VLESS/Vision.
Разбирай по слоям (см. также рунбук диагностики в истории эпика):
1. **Доходит ли трафик до Vision-инбаунда `:10443`** (DNAT vs nginx)? На exit сравни
   счётчик DNAT-правила до/после живого теста:
   ```bash
   iptables -t nat -L PREROUTING -v -n | grep -E 'dpt:443|10443'
   ```
   **Не растёт** → DNAT не матчит: сверь `<ORIGIN_IP>` (на origin `curl -s ifconfig.me`
   — именно egress) и `<EXIT_IP>` (на origin `dig +short <exit-домен>`), поправь
   `/etc/appaz/fastpath-origins.conf` и перекатай `enable-exit-relay.sh`. **Растёт** →
   транспорт ок, иди в п.2.
2. **Рассинхрон `flow` между сторонами** (самая частая причина `EOF`). Сверь живые
   конфиги (`/usr/local/x-ui/bin/config.json`): у клиента инбаунда на exit и у юзера
   аутбаунда на origin `flow` обязан совпадать (`xtls-rprx-vision`). Чаще всего панель
   не сохранила Flow у клиента инбаунда — см. §Шаг A (проверка через БД). ALPN на обеих
   сторонах тоже должен совпадать.

### Откат Части 2 (дёшев на каждом шаге)
1. ORIGIN: вернуть аутбаунд `to-exit-nl` на WS (re-add `wsSettings`, `network:
   ws`, убрать `flow`) → origin снова идёт по КАНАЛУ 1 (bridge-UUID жив).
2. EXIT: снять DNAT/ufw: `bash deploy/enable-exit-relay.sh --disable`.
3. EXIT: выключить/удалить Vision-инбаунд в панели (по желанию).

---

## Pre-flight чек-лист (прод!)
- [ ] Окно низкой нагрузки + TG-нотиф (любой рестарт xray-core = все каналы ноды).
- [ ] [Ч1] `PRAGMA table_info(inbounds)` — колонка `listen` есть.
- [ ] [Ч1] End-to-end реальным клиентом + **тест reboot** (tmpfs `/run`).
- [ ] [Ч2] `<EXIT_IP>` = `dig +short <exit-домен>` (не 127.0.0.1); `<ORIGIN_IP>`
      верный; ufw allow-from только для origin (не общий allow).
- [ ] [Ч2] Порядок строго A → B → C; сквозная проверка до перевода клиентов.
- [ ] Откат отрепетирован (`--revert` / `--disable` / возврат аутбаунда на WS).

## Границы автоматизации (что руками)
- Vision-инбаунд (Шаг A) и origin-аутбаунд (Шаг C) руками — это **legacy-путь**.
  С **M4** оба шага автоматизированы: бэкенд ходит на ноды по SSH через
  forced-command обёртку `deploy/node-agent.sh` (глаголы `create-inbound` /
  `origin-add-exit` / `relay-add-origin`), оркестратор
  `siha-billing/stores/node_orchestrator` (`make_exit` / `link_origin`), кнопки в
  админке (M5). Шаг A = `make_exit` (Vision-инбаунд + DNAT от всех origin-IP),
  Шаг C = `link_origin`/`origin-add-exit` (мульти-exit: N from-cdn инбаундов с
  remark `<имя> | #<exit_id>` + N Vision-outbound + N routing + N nginx-локейшнов).
  Раскатку на боевых нодах по-прежнему инициирует человек (кнопкой), за флагом
  `NODE_SSH_ENABLED`.
- Yandex CDN (Certificate Manager, CDN-ресурс, CNAME) — вне этих скриптов.
- Правки для НОВЫХ нод (дефолтный сокет в `nginx/appaz.conf` + `deploy.sh`) —
  отдельным коммитом ПОСЛЕ пилота (тогда же пересчитать `deploy.sh.sha256`).
