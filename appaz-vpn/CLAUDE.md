# Компонент монорепы: appaz-vpn

VPN-сервер, замаскированный под легитимный HTTPS-сайт (лендинг
cloud-gaming-стартапа). Внутри — VLESS+WS/Reality/gRPC, Hysteria2,
3proxy, панель 3x-ui за nginx. Полное описание архитектуры и портов —
в [`README.md`](README.md) и [`docs/02-architecture.md`](docs/02-architecture.md).

## Место в монорепе и связь с siha-billing

Это **самостоятельный** компонент, добавленный в монорепу `vpn-billing`
рядом с `siha-billing/`. Две половины одного продукта:

- `siha-billing/` — Python-биллинг, ЛК и бот (продаёт доступ).
- `appaz-vpn/` — bash/nginx/config-тулинг, который **разворачивает сами
  VPN-ноды** (те, что 3x-ui-панелью подключаются к биллингу; в HANDOFF
  биллинга они фигурируют как хосты `*.appaz.xyz`).

**Никаких правил из корневого `CLAUDE.md` здесь не применяй.** Тут нет
Python, venv, `sihamigrate`, systemd-юнитов `siha*`, credstore и
`business_settings.json`. Всё это про `siha-billing/`. appaz-vpn —
чистый bash + конфиги, деплой на отдельные VPS под `root`.

## Источник истины для деплоя — ЭТА монорепа

Деплой тянется из монорепы `github.com/MuhammadAmadi/vpn-billing`,
подкаталог `appaz-vpn/`. **Отдельного репозитория `appaz-vpn` больше нет
(удалён) — правь только здесь.**

- `deploy/bootstrap.sh` клонирует `vpn-billing` в `/opt/vpn-billing` и
  через **partial + sparse checkout** оставляет на диске только
  `appaz-vpn/` (Python-бэкенд биллинга `siha-billing/` и внутренние доки
  монорепы на VPN-ноду не попадают). Рабочая директория установщика —
  `/opt/vpn-billing/appaz-vpn`.
- `deploy/deploy.sh` **релокатабелен**: вычисляет `REPO_ROOT` как
  `$(dirname deploy.sh)/..` и обращается к своим файлам через
  `$REPO_ROOT/...`. Поэтому подкаталог его не смущает — при переезде в
  монорепу сам `deploy.sh` менять не пришлось (и его SHA256 не изменился).
- One-liner (`curl … bootstrap.sh | bash`) теперь делает публичной **всю**
  монорепу на время установки, поэтому в `README.md` рекомендуемым сделан
  приватный клон с PAT. Не возвращай публичный one-liner в «рекомендуемые»
  без явной просьбы.

## Два способа доставки appaz-vpn на ноду

1. **Git-путь** (`deploy/bootstrap.sh`) — нода клонит монорепу с GitHub
   (partial + sparse, только `appaz-vpn/`). Нужен публичный репо или PAT.
2. **Мастер-путь** (`deploy/master/`, удобен при частом поднятии нод) —
   свой мастер держит монорепо и раздаёт нодам тарбол **только**
   `appaz-vpn/` по HTTPS. На ноду едет ~60 KB, git/PAT не нужны, бэкенд
   биллинга не светится. Части: `deploy/master/publish.sh` (на мастере:
   пакует `appaz-vpn/` + рендерит node-bootstrap с зашитым `BASE_URL`),
   `deploy/master/bootstrap-node.sh.template` (шаблон, `@BASE_URL@`
   подставляется при публикации — руками не правь на ноде),
   `deploy/master/nginx-appaz-deploy.conf.example` (nginx-локейшн),
   `deploy/master/node-cmd.sh` (генератор команды ноды с кешем CF-токенов
   **по зонам** + общие TG-креды — секреты в root-only
   `/etc/appaz/node-deploy-secrets.env`, вне git и вне раздачи).
   Нода: `curl -sSL https://МАСТЕР/appaz-deploy/<TOKEN>/bootstrap.sh | bash`
   (или готовая команда из `node-cmd.sh` — тогда токены подставлены и не
   спрашиваются).
   **После любой правки в `appaz-vpn/` перезапусти `publish.sh` на мастере**
   — иначе ноды тянут старый тарбол. Детали — `docs/08-master-serve.md`.
   **Раскатать обновлённый node-agent на УЖЕ поднятые ноды — одной командой:**
   `deploy/master/update-agent-all.sh` (после `publish.sh`) идёт по списку
   `/etc/appaz/nodes.list` и гоняет `update-agent.sh` на каждой по личному root-SSH
   мастера (сводка + `ONLY=` для точечного прогона). Пример списка —
   `deploy/master/nodes.list.example`. Обновлять по одной ноде руками больше не
   нужно.

## Поток запуска на ноде: tmux → init-server.sh → deploy.sh

Оба bootstrap'а (git- и мастер-путь), скачав `appaz-vpn/`, запускают установку
**в tmux** (сессия `appaz-deploy`) — чтобы пережить обрыв SSH на pre-flight-шаге
(смена порта/пароля). Из-за `curl|bash` авто-attach может упасть
(`can't use /dev/tty`) — тогда bootstrap создаёт **отделённую** сессию
(`tmux new-session -d`) и печатает `tmux -u attach -t appaz-deploy` для ручного
подключения. **Флаг `-u` обязателен** (иначе кириллица ломается); UTF-8 также
включается до старта tmux (`LANG=C.UTF-8`, `tmux -u`).

Внутри tmux идёт `deploy/init-server.sh` — интерактивный **pre-flight**:
на «n» сразу отдаёт управление `deploy.sh`; на «y» — имя сервера + цветной
промпт, UTF-8-локали, nano, `apt upgrade`, смена порта SSH + отключение
пароля (preset/вручную). Перед отключением пароля проверяет ключ в
`/root/.ssh/authorized_keys` (нет ключа → пароль НЕ отключает — защита от
блокировки), делает `sshd -t`, экспортирует `SSH_PORT` для `deploy.sh`.
Меняешь этот флоу — правь `init-server.sh`, а не `deploy.sh`.

**ФРОНТ удалён (ноя-2026):** фича «сменный входной IP перед нодой» (setup-front.sh,
`run_front`, вопрос «Это ФРОНТ?», node-agent `allow-front`/`set-front-relay`,
attach/detach-front, колонки `servers.front_*`) убрана целиком — была не доработана
(решение владельца). При необходимости — восстановить из git-истории.

**БЕК в том же bootstrap (ноя-2026):** `init-server.sh` спрашивает «Это БЕК (egress-шлюз)?».
Да → `run_back` (минует `deploy.sh` — беку xray/панель не нужны): **(0) ставит `curl`+`jq`**
(`bek_ensure_deps`: `deploy.sh` пропущен, а они нужны СРАЗУ — curl тянет egress-ключ, jq собирает
enroll-JSON И нужен САМОМУ `node-agent.sh egress-gw` на беке; без них «jq: command not found» →
бек не прикрепляется и egress не поднимается, боевой баг ноя-2026); **(1) ufw-lockdown**
(`bek_firewall_lockdown`: deny incoming + allow только SSH; полный allow от exit по IPIP добавит
`setup-egress.sh ROLE=gw`); **(2) АВТО-ставит egress-ПУБЛИЧНЫЙ ключ** (`install_egress_pubkey`:
тянет строку authorized_keys с мастера `GET /api/node/egress-pubkey?token=` — деплой-токен, гейт
`NODE_ENROLL_ENABLED` — и кладёт в `/root/.ssh/authorized_keys`, forced-command → node-agent; БЕЗ
ручной вставки, что раньше путали); **(3) backend-ключ** опционально (легаси прямой путь мастер→бек
при `EGRESS_VIA_EXIT_ENABLED=off`). Вход по паролю закрывает общий промпт «Закрыть вход по паролю?»
(анти-локаут внутри). **Саморегистрация:** в конце run_back спрашивает «Прикрепить бек к карточке
EXIT по id?» → POST `/api/node/enroll-bek` (bek_host=публичный IP, bek_ssh_port=`sshd -T`) →
мастер пишет поля карточки + (push_egress_back) поднимает egress. Так один `curl … bootstrap.sh |
bash` поднимает ноду ИЛИ бек с МИНИМУМОМ ручного. Детали — «Бек (egress через IPIP)» ниже.

**Саморегистрация EXIT на мастере (ноя-2026):** в конце `deploy.sh` (ROLE=exit, панель)
спрашивает «Добавить/обновить карточку на мастере? новая/изменить id?» → POST
`/api/node/enroll-exit` с панель-кредами ноды (report.sh XUI_*: host/port/base_path/api_token/
ssh_port) → мастер создаёт (is_active=false) или обновляет карточку; если у карточки есть бек —
перезаводит туннель. Общая либа — `deploy/lib/enroll.sh` (enroll_base/_available/_payload/_post,
offline-тест `tests/test-enroll.sh`). Авторизация — деплой-токен (NOTIFY_RELAY_TOKEN), гейт на
мастере `NODE_ENROLL_ENABLED` (деф. off → 404). git-путь без токена → промпты пропускаются.

**Пароль на токен (ноя-2026):** если владелец защитил токен паролем в админке, поднятие ноды
требует его. `bootstrap-node.sh.template` после установки curl POST'ит `/api/node/token-auth`
{token,password}: нет пароля/старый мастер → продолжаем; 401 → спрашивает пароль (или берёт из
env `NODE_TOKEN_PASSWORD`), получает HMAC-тикет и экспортирует `NODE_TOKEN_TICKET`. `lib/enroll.sh`
шлёт его заголовком `X-Token-Ticket` — мастер требует его в enroll, когда у токена есть пароль.
TG-реле (`notify.sh`) тикет НЕ шлёт (чтобы не ломать уже поднятые ноды). Функции авторизации — в
маркер-блоке `# >>> token-auth` шаблона, offline-тест `tests/test-token-auth.sh`. deploy.sh не
трогался (шаблон/libs не под SHA256-гейтом). ⚠️ После обновления — `publish.sh` + «Опубликовать
все» (чтобы раздаваемый bootstrap нёс шаг авторизации).

**Имя сервера для клиентов — ФЛАГ по номеру (ноя-2026):** в конце `deploy.sh` (enroll-exit) нода
тянет список «флагов» (клиентских имён карточек) с мастера (`lib/enroll.sh` `enroll_fetch_flags`
→ `GET /api/node/server-flags?token=`) и показывает НОМЕРАМИ; выбранный номер едет в enroll как
`flag_choice`, мастер резолвит его в `display_name` из своего списка. ТЕХНИЧЕСКОЕ имя карточки =
`hostname` (из приглашения/переименования) — шлётся всегда. `run_back` (бек) шлёт `bek_name=hostname`
в enroll-bek. ⚠️ deploy.sh менялся → `deploy.sh.sha256` пересчитан. Offline — `tests/test-enroll.sh`.

**Флаг-ПРЕФИКС у КАЖДОГО создаваемого подключения (ноя-2026):** выбранный флаг ставится не только в
`display_name` карточки, но и в remark КАЖДОГО инбаунда, что `apply-templates.sh` создаёт на ноде:
`🇳🇱 xHTTP | @tpl5`. Мастер (`GET /api/node/server-flags`) отдаёт у каждого флага `emoji` + 2-буквенный
`code` (region-indicator→буквы считает МАСТЕР, нода Unicode-мат не делает). `deploy.sh` выбирает флаг
ОДИН раз ДО `apply-templates.sh` и экспортирует `FLAG_EMOJI`/`FLAG_CODE` (+ `_flag` для enroll).
`apply-templates.sh build_remark_flag` (маркер-блок `# >>> build-remark-flag`, зеркало
`conn_templates.build_remark`): `<FLAG_EMOJI> <имя> | @tpl<id>`; плейсхолдер **`[flag-tag]`** в имени
шаблона → КОД страны (`[flag-tag] xHTTP` на NL → `🇳🇱 NL xHTTP`, на LV → `🇱🇻 LV xHTTP`); нет
`FLAG_EMOJI` → без префикса (как раньше). Offline — `tests/test-apply-templates.sh` (флаг-кейсы).

**apply-templates.sh — host/SNI + сокеты + reality (ноя-2026):** шаблон несёт домен ИСХОДНОЙ
ноды (ws `host`/xhttp `host`/`socket.appaz.xyz`, hysteria `tlsSettings.serverName`, externalProxy
`dest`/`sni`), а должен — домен ЭТОЙ ноды. `deploy.sh` передаёт `NODE_DOMAIN="$DOMAIN"`;
`substitute_node_host_blob` (маркер-блок `# >>> substitute-node-host`, jq-зеркало
`conn_templates.substitute_node_host`) подставляет его во все host/SNI не-reality полей.
**REALITY** (`realitySettings.serverNames`/`dest`) — камуфляж-домен, НЕ домен ноды → не трогаем;
если есть reality-шаблон, скрипт интерактивно спрашивает SNI (Enter=из шаблона, либо вручную →
`REALITY_SNI` переопределяет). **Unix-сокеты:** если шаблон слушает `/run/xray/*.sock`, на свежей
ноде нет каталога/`RuntimeDirectory=xray` → xray не поднимает инбаунд (боевой скрин); функция
`ensure_xray_runtime_dir` (зеркало migrate-unix-sockets шаг 1) создаёт каталог + systemd drop-in и,
если каталог создан впервые, рестартит x-ui. **nginx-upstream на сокет (`sync_socket_nginx`,
ноя-2026):** мало забиндить сокет — nginx канала по умолчанию проксирует на `127.0.0.1:<port>`
(боевой кейс: inbound на сокете, nginx на TCP → канал мёртв, правили nginx вручную). После
создания инбаундов `sync_socket_nginx` переводит upstream `127.0.0.1:<port>`→`unix:<sock>:`
(и `proxy_pass`, и `grpc_pass`) ПО ПОРТУ инбаунда в `APPLY_NGINX_SITE`
(`/etc/nginx/sites-available/appaz`), точечно, сохраняя остальной конфиг локации. Идемпотентно
(нет `127.0.0.1:port` → no-op); `nginx -t` + ОТКАТ из бэкапа при провале; нет локации с портом →
WARN (новый канал — локацию прописать вручную). ⚠️ только `apply-templates` (node bring-up); путь
кнопки «Применить шаблоны» (node-agent `create-inbound`) nginx НЕ синкает — там каналы уже есть.
Параметризация для offline-теста: `XRAY_RUN_DIR`/`APPLY_SYSTEMD_DIR`/`APPLY_SYSTEMCTL`/`NODE_DOMAIN`/
`REALITY_SNI`/`APPLY_NGINX_SITE`/`APPLY_NGINX_BIN`. Тесты — `tests/test-apply-templates.sh`.

**enroll — видимая причина ошибки (ноя-2026):** `enroll_post` убрал `curl -f` (он глушил тело на
4xx/5xx → нода писала «нет ответа»). Теперь берёт HTTP-код через `-w` и печатает `HTTP <код> <тело>`
→ видно `disabled` (NODE_ENROLL_ENABLED off + рестарт sihaweb), `token_locked` (у токена пароль —
поднимать через bootstrap со вводом пароля), `card_not_found`. Offline — `tests/test-enroll.sh`.

### SSH: отключение пароля = sshd FIRST-WINS (не last), проверка через `sshd -T`

⚠️ sshd для КАЖДОГО ключа берёт **ПЕРВОЕ** встреченное значение
(`man sshd_config`: "the first obtained value will be used") — НЕ последнее (частая
ловушка, в nginx и многих конфигах наоборот). `sshd_config.d/*.conf` читаются по
АЛФАВИТУ, `Include` на Ubuntu стоит вверху → `50-cloud-init.conf` (`PasswordAuthentication
yes`) побеждает наш `99-custom.conf` (`no`) → пароль по факту ОТКРЫТ, хотя агент
«отключил» (боевой баг окт-2026). **Истина — ТОЛЬКО `sshd -T`** (эффективный конфиг), а
не то, что мы записали в свой файл.

Общая либа **`deploy/lib/ssh-harden.sh`** (источается `init-server.sh` и `node-agent.sh`):
`ssh_neutralize_pwauth` комментит конкурирующий `PasswordAuthentication yes` во ВСЕХ файлах
кроме `99-custom.conf` (бэкап+маркер, идемпотентно, только `yes` — `no` безвредны),
`ssh_cloudinit_pwauth_off` → cloud-init `ssh_pwauth: false` (чтобы не вернул после ребута),
`ssh_effective_pwauth` → значение из `sshd -T`. **Анти-локаут сохранён**: нет ключа в
`/root/.ssh/authorized_keys` → пароль НЕ отключаем. Уже поднятые ноды чинятся глаголами
node-agent **`audit-ssh`** (read-only) / **`harden-ssh`** (идемпотентно, `sshd -t`+reload+
сверка `sshd -T`), раскатка нового агента — `publish.sh` + `update-agent-all.sh`; затем
в биллинге **Админка → Серверы → «SSH: проверить» / «SSH: закрыть пароль»** (по всем нодам
разом: бэкенд `node_orchestrator.harden_ssh_all_nodes` → `/api/nodes/harden-ssh` →
глагол audit-ssh/harden-ssh, требует `NODE_SSH_ENABLED`). Офлайн-тест —
`deploy/tests/test-ssh-harden.sh`. Новый конкурирующий ключ sshd правь тем же приёмом
(нейтрализуй в чужих файлах + сверяйся с `sshd -T`), не «записал свой drop-in и поверил».

`deploy.sh` читает из окружения `DOMAIN`, `EMAIL`, `CF_TOKEN`, `TG_BOT_TOKEN`,
`TG_CHAT_ID`, `SSH_PORT` — переданные заранее вопросы не задаются (на этом
построен `node-cmd.sh`). Секреты `deploy.sh`/`init-server.sh` НЕ хранит.

## Multi-IP нода: пост-настройка одной командой (`finalize-node.sh`)

`deploy.sh` ставит базу (nginx/xray/3x-ui/cert/3proxy/хоппинг-REDIRECT/
изоляция панели/server_name). Всё, что специфично для **multi-IP**
(nginx на один IP, DNAT-хоппинг, единый выходной IP, маскировка
Hysteria-IP, BBR+MTU) вынесено в отдельные скрипты и объединено в
**`deploy/finalize-node.sh`** — запускается ОДИН раз **после** создания
инбаундов в 3x-ui (с назначенными listen-IP) и выставления `port_hop` в
админке биллинга. Порядок (важен!):

1. `net-tune.sh` — BBR + авто-MTU (стабильность/буферизация видео).
2. `bind-nginx-ip.sh` — nginx `listen <HTTP-IP>:443` вместо `0.0.0.0:443`
   (иначе xray не поднимет REALITY/Hysteria на своих `<IP>:443` →
   **xray-core падает целиком**). Меню выбора IP. Делает `restart nginx`
   (не reload — сужение wildcard→IP reload не умеет) + `restart x-ui`.
3. `fix-hysteria-hopping.sh` — заменяет глобальный
   `REDIRECT --to-ports 443` (бьёт в primary IP) на per-IP
   `DNAT --to-destination <HY-IP>:443` в `/etc/ufw/before.rules`
   (+ снимает живое старое REDIRECT, `ufw reload` его не сбрасывает).
4. `mask-hysteria-ip.sh` — `listen <HY-IP>:443 ssl` + `Alt-Svc: h3`
   (закрывает палево «UDP:443 открыт, TCP:443 закрыт»). Только ПОСЛЕ
   bind-nginx-ip; повторный `bind-nginx-ip` затрёт — не гонять после mask.
5. `set-egress-ip.sh` — `src <IP1>` у default-route → все каналы выходят
   с одного IP (для антифрода Instagram при переключении каналов в HAPP).
   Без SNAT (тот порвал бы ответы на входящие REALITY/Hysteria).

**Шаги 2 (ВХОД) и 5 (ВЫХОД) можно запускать С МАСТЕРА по SSH** (ноя-2026): `bind-nginx-ip.sh`/
`set-egress-ip.sh` умеют НЕИНТЕРАКТИВНЫЙ режим — env `HTTP_IP`/`EGRESS` задаёт IP явно,
`APPAZ_NONINTERACTIVE=1` запрещает вопросы, `DRY_RUN=1` — только план (интерактив как было —
fallback). Глаголы node-agent: `list-ips` (read-only авто-детект: ips/taken/free/nginx_ip/egress),
`set-ingress-ip <b64{ip,dry_run}>`, `set-egress-ip <b64{ip,dry_run}>`. nginx -t / ipify + авто-откат
живут В СКРИПТАХ. Бэкенд: `node_orchestrator.list_node_ips`/`set_node_ingress_ip`/`set_node_egress_ip`
+ секция «Multi-IP: вход/выход» в карточке ноды. Офлайн-тест — `deploy/tests/test-node-ips.sh`.
Глаголы в whitelist (node-agent + `core/node_ssh`). Шаги 1/3/4 (net-tune/hopping/mask) пока только
НА НОДЕ (`finalize-node.sh`). `deploy.sh` НЕ трогался.

Диагностика (read-only): `node-doctor.sh` (сверка путей nginx↔xray,
каналы), `node-stability.sh` (conntrack/MTU/loss/egress — «нода/датацентр
vs ТСПУ»). gRPC upload медленный **архитектурно** (HTTP/2-окно × RTT
через nginx) — не баг; основные каналы WS/xHTTP/REALITY/Hysteria.

### xHTTP через nginx = только packet-up, upload медленный (архитектура)

Не гоняй `stream-up`/`stream-one` на xHTTP-инбаунде, который проксируется
через nginx (КАНАЛ 4, `proxy_pass http://127.0.0.1:10006`). Проверено на
P2G-Netherlands-1: при `mode: stream-up` в `access.log` видно **много
коротких парных запросов** `GET/POST /api/sync/state/<uuid> HTTP/2 200` к
разным session-UUID — это packet-up-паттерн, а НЕ один длинный POST. nginx
при этом всё отдаёт `200`, `error.log` пуст, `client_body_timeout 36000s`
применён — фронт готов принять длинный поток, но клиентское ядро
(HAPP/Xray) честный дуплекс не согласует и откатывается на packet-up
(симптом у пользователя — «нет пинга» при включённом stream-up).

Причина: nginx ходит на upstream по **HTTP/1.1**, а stream-one/stream-up
хочет полный дуплекс H2 end-to-end. Это то же ограничение, что и у gRPC
(окно HTTP/2 × RTT). **Не чинится таймаутами.** Практика:
- xHTTP оставляем на `auto` (= packet-up): отличный download, слабый
  upload — это «download-канал» в корзинах HAPP;
- upload-тяжёлые сессии едут по **WS (КАНАЛ 1/2) и REALITY/Hysteria** —
  там аплоад полноценный (HAPP сам выберет по пингу);
- единственный способ дать xHTTP быстрый аплоад — увести его **мимо
  nginx** на свой `<IP>:443` в xray (как REALITY/Hysteria в multi-IP), но
  это ломает маскировку «всё под одним HTTPS-сайтом» и требует отдельный
  IP — по модели «нода-расходник» не окупается.

## Unix-сокеты для локальных хопов nginx↔xray

Локальные хопы `nginx → xray` (127.0.0.1:PORT на одной машине) можно перевести
на unix-сокеты `/run/xray/*.sock` — скрипт **`deploy/migrate-unix-sockets.sh`**
(идемпотентный, `--dry-run`/`--revert`). Каналы (join-ключ — номер порта):
10000→`ws1`, 10005→`ws2`, 2053→`grpc`, 10006→`xhttp`, origin `from-cdn`→`bridge`.
Правила, которые легко нарушить:

- **`,0666` в конце `listen`** обязательно (`"/run/xray/ws1.sock,0666"`): xray
  слушает от root, nginx (`www-data`) коннектится, общей группы нет. Директория
  `/run/xray` — 0755.
- **`/run` — tmpfs, не переживает reboot** → нужен systemd drop-in
  `RuntimeDirectory=xray` (скрипт ставит его в `x-ui.service.d`/`xray.service.d`
  ДО смены listen). Без него первый reboot уронит каналы. Тест reboot обязателен.
- **Смена `listen` у 3x-ui = НЕ hot-reload → полный рестарт xray-core** → все
  каналы ноды падают на секунды ВМЕСТЕ. Один проход = один `restart x-ui`; окно
  низкой нагрузки + TG-нотиф. Инбаунды правятся прямой правкой БД панели
  (`UPDATE inbounds SET listen=… WHERE port=…`), как в
  `isolate_panel_behind_nginx`; поле `Listen` бэкенд 3x-ui как IP не валидирует.
- **БД панели бывает SQLite ИЛИ PostgreSQL** (на нагруженных нодах, 1–5к клиентов
  — postgres). Тип берётся из `/etc/x-ui/install-result.env` (`XUI_DB_TYPE`,
  фолбэк `/etc/default/x-ui`), доступ — `sqlite3 /etc/x-ui/x-ui.db` или
  `sudo -u postgres psql -d xui` (как в `deploy.sh`). `migrate-unix-sockets.sh`
  определяет тип сам; авто-откат `listen` — SQL-запросом на снятое «до» значение
  (не `cp` файла, т.к. у postgres файла БД нет). Колонки: `listen text`,
  `port bigint` → `WHERE port=2053` без кавычек.
  - **`lib/xui-db.sh` (node-agent, НЕ migrate) — инбаунд должен быть виден ПАНЕЛИ.**
    `create-inbound` пишет инбаунд прямым SQL (API создания инбаунда в 3x-ui нет). Чтобы
    панель (UI/API) его показала, важны ДВЕ вещи — обе были багом на #2/#3:
    - **`user_id` (подтверждённая причина #2/#3).** Форк 3x-ui скоупит `inbounds/list`
      по юзеру API-токена. `db_insert_inbound` хардкодил `user_id=1`, а админ панели был
      `user_id=2` → наш `:10443` (в правильной БД, postgres) был СКРЫТ → `add_bridge_client`
      «не найден на панели». Теперь `user_id` берётся у СУЩЕСТВУЮЩИХ инбаундов (тот же
      админ). А если инбаунд уже создан старой версией с чужим `user_id` — **само-ремонт**:
      `UPDATE user_id` + `rc=3`, `create-inbound` рестартит x-ui (панель перечитает).
    - **`enable` (само-ремонт, ноя-2026).** Если инбаунд на этом порту ЕСТЬ, но **выключен**
      (`enable=0`/`false`), xray не поднимает его `listen` → `/run/xray/from-cdn-<id>.sock`
      НЕ создаётся → exit/обход «связан, но мёртв» (панель показывает связь, сокета нет,
      клиент 502). Раньше `db_insert_inbound` на «exists» чинил только `user_id` → disabled
      leftover от churn `clean-exits`/relink оставался мёртвым, а `link_origin`/«Связать с
      экситами» рапортовали `inbound=exists`/ok. Теперь на «exists» проверяется и `enable`:
      выключен → `UPDATE enable` + `rc=3` (вызывающий рестартит x-ui). ⚠️ `origin-add-exit`
      раньше рестартил только на `irc=0` — добавлен `irc=3` (иначе ремонт не доезжал до
      рантайма; `create-inbound` уже рестартил на `rc=3`). Тест — `test-xui-db.sh`
      (само-ремонт enable: 0/f/false/no → rc=3+UPDATE; вкл → rc=2 без UPDATE).
    - **Коллизия порта origin-add-exit (ноя-2026).** Порт from-cdn инбаунда = `base_port+exit_id`
      (`_origin_add_exit_spec`). Если этот порт уже занят ЧУЖИМ инбаундом (remark НЕ
      оканчивается на `| #<id>` — напр. тест-инбаунд владельца), `db_insert_inbound` идемпотентен
      ПО ПОРТУ → вернул бы «exists», а наш входящий НЕ создался бы (боевой кейс: тест-инбаунд на
      8014 занял порт exit #4 → бэкенд рапортует «связан», входящего и сокета нет). `origin-add-exit`
      ТЕПЕРЬ перед insert проверяет remark на порту и при чужом — `emit false` с чёткой причиной
      («порт N занят чужим инбаундом … освободи/перемести»), а не врёт «ok». Наш (`…| #<id>`) —
      проходит штатно. Логика — суффикс-матч `| #<id>` (как `origin-del-exit`; `#4`≠`#40`).
    - **Тип БД (ground-truth, устойчивость).** При пустом `XUI_DB_TYPE` фолбэк был слепой
      `sqlite` (мог писать мимо postgres-панели). Теперь `xui_dbtype` пробует по факту
      (`_xui_probe_dbtype`): postgres `xui` с непустой `inbounds` → postgres; иначе sqlite
      с инбаундами → sqlite; иначе дефолт sqlite. Явный `XUI_DB_TYPE` по-прежнему главнее
      (на проде он и задан — поэтому детект был ок, а бил именно `user_id`).
    `create-inbound` эмитит `db=<backend>` в вывод/audit (видно по логам). Офлайн-тест —
    `deploy/tests/test-xui-db.sh` (фейковые sqlite3/psql в PATH, реальной БД не нужно).
    `migrate-unix-sockets.sh` НЕ трогали (стабилен) — его детект прежний.
  - **`make-lifeline` — боевые фиксы (сен-2026).** (1) *Seed xray-шаблона.*
    `db_find_template_key` находит строку `xrayTemplateConfig` в `settings`, но на
    ВАНИЛЬНОЙ exit-ноде её НЕТ (3x-ui держит дефолт компилированным; кастомит её только
    origin через `deploy.sh ROLE=bridge`) → make-lifeline падал «не нашёл xray-шаблон».
    Новый `db_ensure_template_key` при отсутствии строки ЗАСИДИВАЕТ `xrayTemplateConfig`
    из ЖИВОГО конфига (`/usr/local/x-ui/bin/config.json`, путь переопределяем
    `XUI_LIVE_CONFIGS` для теста): сохраняет outbounds/routing/policy/dns/log, оставляет
    api-инбаунд (dokodemo-door), ВЫРЕЗАЕТ клиентские инбаунды (их 3x-ui до-инжектит из БД
    — иначе дубль). (2) *Клиент — через 3x-ui API, НЕ сырым SQL из node-agent.*
    node-agent создаёт lifeline-инбаунд с `clients=[]`; общий `LIFELINE_UUID` вешает
    **бэкенд** (`panel/xray_api.add_bridge_client`, как для bridge-клиента make_exit) —
    API пишет клиента И в `settings.clients` (xray-ядро), И в реестр `client_traffics`
    (панель: вкладка «Клиенты», удаление/тумблер). **Панель — API КЛИЕНТ-СУЩНОСТЕЙ
    (`/panel/api/clients/*`): клиент = сущность по email, привязанная к N инбаундам.**
    Идемпотентность и un-smear — по СУЩНОСТИ (`_v32_get`=`clients/get`), НЕ по
    `clientStats`/`settings` (панель их синтезирует → врут). Логика `add_bridge_client`:
    сущность ровно на целевом инбаунде → «exists»; привязана НЕ туда (размазана) → снести
    целиком `_v32_delete` (`clients/del` — со ВСЕХ инбаундов) + создать начисто; нет →
    создать; страховка на гонку — `_looks_like_dup_email` → `clients/del`+повтор.
    ⚠️ **UN-SMEAR — через `clients/del`, а НЕ легаси `/panel/api/inbounds/{id}/delClient/{uuid}`:
    тот на ЭТОЙ панели отдаёт 404** (боевой баг nl#4, лог `[lldiag]` показал `delClient
    inbound=2..6 HTTP 404` → un-smear молча снимал 0, `clients/add` падал «email already in
    use»). Прежний `_purge_email_from_others`(delClient) + сырой SQL
    `db_purge_lifeline_from_others` — **убраны** как ошибочные. Заодно чинит «клиента не видно
    на панели» (Amsterdam): старая идемпотентность по `clientStats` врала «exists», а сущности
    не было → `clients/add` не звался. `db_drop_orphan_clients` (node-agent, ОСТАЁТСЯ) — снимает
    settings-only остаток с САМОГО lifeline-инбаунда перед add.
    **Грабли (не повторять):** писать клиента сырым SQL из node-agent НЕЛЬЗЯ — панель ведёт
    клиента в `client_traffics`, а SQL реестр не создавал (клиент не виден во вкладке
    «Клиенты» и не удалялся); досоздание реестра вторым SQL падало на части нод (схема) —
    откатано (клиента добавляет только бэкенд-API).
    ⚠️ **НЕ чистить клиентов «по пустому id»**: у Hysteria2-клиентов в 3x-ui `id`/`password`
    ПУСТЫ ШТАТНО — это ЖИВЫЕ юзеры (боевой инцидент: чуть не снесли ~30 Hysteria-клиентов
    на inbound-3; empty-id-удаление откатано). Ошибка панели «empty client ID» при ручном
    Save — квирк UI на Hysteria-инбаунде, НЕ коррупция. Тесты — `deploy/tests/test-xui-db.sh`
    (node-agent SQL: template-seed + orphan-drop) + `siha-billing/tests/test_bridge_client.py`
    (add_bridge_client на API клиент-сущностей: absent/exactly/smeared/dup-retry) +
    `test_eligible_inbounds.py` (registry-хелперы).
- **Панель 3x-ui за nginx (`https://127.0.0.1:PANEL`) на сокет НЕЛЬЗЯ** — её
  Go-веб-сервер жёстко `net.Listen("tcp", …)` (не xray-core). Остаётся на
  loopback — так и задумано, не «чинить».
- nginx-синтаксис: `proxy_pass http://unix:/run/xray/ws1.sock:;` (пустой
  URI-хвост после `:`), gRPC — `grpc_pass grpc://unix:/run/xray/grpc.sock;`.

Рунбук (пилот + раскатка) — `docs/09-unix-sockets-and-fastpath.md`. Правки под
НОВЫЕ ноды (дефолтный сокет в `nginx/appaz.conf` + `deploy.sh`) — отдельным
коммитом ПОСЛЕ пилота (+ пересчёт `deploy.sh.sha256`).

## Роль ноды: `ROLE=exit` (по умолчанию) | `ROLE=bridge` (CDN-мост)

`deploy.sh` умеет две роли (env `ROLE`, дефолт `exit` = прежнее поведение,
инвариант «ничего не меняется без ROLE=bridge»):

- **`exit`** — обычная загран-нода (WS/gRPC/Reality/Hysteria, все порты).
- **`bridge`** — CDN-мост (origin в РФ). Отличия, зашитые под `if [ "$ROLE" =
  "bridge" ]`: ufw только 80/443 (+SSH/панель); 3proxy off; port-hopping не
  спрашивается; nginx `map OPTIONS→POST` (`$bridge_method`) + буферы под padding
  + `/cdn-check` + xHTTP-локейшн `${BRIDGE_PATH}`→`127.0.0.1:${BRIDGE_PORT}`
  (conf.d `00-siha-bridge.conf` + snippet `siha-bridge-locations.conf`,
  `include` в server-блок `appaz`); standalone **xray** (`/usr/local/etc/xray/
  config.json`) — xHTTP `packet-up`+padding inbound → **VLESS+WS+TLS на
  СУЩЕСТВУЮЩИЙ WS-канал exit'а** (bridge-UUID). Заглушка дефолт `SITE=siha`.
  - **⚠ standalone-xray создаётся ТОЛЬКО если 3x-ui НЕ ставится** (окт-2026,
    требование владельца «при 3x-ui standalone не плодить»). Флаг
    `BRIDGE_STANDALONE`: `0` при `INSTALL_XUI=1`, иначе `1`. При 3x-ui ШАГ 4b
    (standalone config/сервис `xray`) и вопросы про exit (`EXIT_*`,
    `BRIDGE_CLIENT_UUID`) **пропускаются** — инбаунд/аутбаунд моста заводится
    В ПАНЕЛИ (from-cdn на `127.0.0.1:${BRIDGE_PORT}`, xhttp packet-up, path
    `${BRIDGE_PATH}`) или бэкендом через «link origin». `BRIDGE_PATH`/
    `BRIDGE_PORT` спрашиваются всегда (их знает nginx-локейшн). Без 3x-ui —
    прежний полный standalone-туннель.

Ключевое (проверено на `origin.siha.one` ↔ `nl.appaz.xyz`, Yandex CDN):
- `Vision`/`Reality` **нельзя** за nginx (нужен сырой TLS) → тоннель origin→exit
  по умолчанию (то, что генерит `deploy.sh ROLE=bridge`) идёт по **WS** (его nginx
  exit'а проксирует). Upload медленнее (HTTP/2-окно, см. «xHTTP через nginx»), но
  обход download-ориентирован — ок. **Fast-путь (быстрее по аплоаду):** перевести
  тоннель на **VLESS+TCP+TLS+Vision** и завернуть трафик от IP origin **DNAT'ом**
  на xray :10443 в обход nginx — `deploy/enable-exit-relay.sh` + ручная правка
  Vision-инбаунда/аутбаунда в 3x-ui, рунбук `docs/09-unix-sockets-and-fastpath.md`
  (WS остаётся как legacy/фолбэк).
- На exit-ноде **инфра не меняется** — добавляется только bridge-UUID клиентом в
  её WS-инбаунд (`EXIT_UUID`). Один мост → несколько exit'ов = несколько
  inbound/outbound/локейшнов (per-exit path `/exit-<id>`) — в v1 скрипта ОДИН
  фиксированный exit. **Мульти-exit автоматизирован (M4):** бэкенд по SSH через
  `deploy/node-agent.sh` (глаголы `dump-config`/`origin-add-exit`/`create-inbound`/
  `relay-add-origin`) КЛОНИРУЕТ живой рабочий конфиг ноды по-exit — from-cdn
  инбаунд **на unix-сокете** (`/run/xray/from-cdn-<id>.sock`, nginx `proxy_pass
  http://unix:…:;`) с remark `<имя> | #<id>` + Vision-outbound + routing в
  xray-шаблоне; кнопки в админке биллинга. **make_exit** создаёт на exit Vision-релей
  `from-origin-vision` (vless+tcp+tls, :10443) + DNAT origin-IP→:10443; bridge-клиента
  вешает через 3x-ui API (`clients/add`). Этот релей — ТОЛЬКО для тоннеля, клиентам в
  `/sub` НЕ отдаётся (бэкенд `_is_bridge_relay_inbound` прячет его из клиентских
  подписок ПО МАРКЕРУ в remark — `NODE_BRIDGE_INBOUND_MARKERS`, дефолт
  `from-origin-vision,origin-exit`; исключаем по имени, не по vless+tcp+tls, чтобы
  будущий клиентский vless+tcp+tls не спрятать). Детали — корневой `HANDOFF.md`
  (блок «M4 — SSH-оркестрация нод»).
- **Батч-рестарт x-ui в link_origin.** `origin-add-exit` принимает `--no-restart` — тогда
  НЕ рестартит x-ui сам (возвращает `restart_pending`), а `link_origin` шлёт ОДИН глагол
  `restart-xui` в конце. N exit'ов → 1 рестарт (1 моргание клиентов, не N). Оба глагола
  в whitelist (node-agent.sh + `core/node_ssh.WHITELIST_VERBS`).
- **Чистка недействительных связей origin↔exit (Task A, глагол `origin-del-exit`).**
  `link_origin` ИДЕМПОТЕНТНО пропускает уже-размеченные exit'ы (маркер `| #<id>`), поэтому
  сам НЕ чинит три кейса, когда связь на origin стала неверной: (1) exit удалён из БД,
  (2) exit выключен (`is_active=false`/стал origin), (3) **сменился домен/IP exit'а** — адрес
  `to-exit-<id>` на origin устарел (частый кейс: тот же server_id, но перезаписали данные ноды).
  Обратка `origin-add-exit`: глагол **`origin-del-exit <b64{exit_id}> [--no-restart]`** удаляет
  from-cdn инбаунд (`DELETE … remark LIKE '%| #<id>'`, суффикс-матч: `#5`≠`#50`) + outbound
  `to-exit-<id>` и его routing-правило из xray-шаблона (jq `select(.tag != …)` — анти-коллизия
  `to-exit-5`≠`to-exit-50`); nginx-локейшн `/exit-<id>` НЕ трогаем (детерминирован по id,
  переиспользуется при пере-связке, у мёртвого exit безвреден). Идемпотентно; `--no-restart`
  для батча. Детект кейса (3) — `dump-config` теперь отдаёт **`to_exit_addrs`** `{exit_id:
  address}` (адрес каждого `to-exit-<id>`), бэкенд сравнивает с доменом exit в БД. Бэкенд:
  чистая `node_orchestrator.classify_stale_exits` (gone/disabled/repoint/keep, тест=бой) +
  `clean_origin_exits(dry_run,relink)` → endpoint `POST /api/origin/{id}/clean-exits` → кнопка
  «Убрать недействительные связи» в модалке провижна origin. `relink=true` (деф.) — после чистки
  пере-связать активные (для смены домена ОБЯЗАТЕЛЕН — удаление без пере-создания потеряло бы
  exit; поэтому repoint помечается только при relink). `dry_run=true` (деф.) — только план.
  Офлайн-тест глагола — `deploy/tests/test-origin-del-exit.sh`. Глагол в whitelist (оба места).
- **`deploy.sh` авто-ставит backend-ключ.** env `BACKEND_NODE_PUBKEY` (нод-ограниченный
  forced-command ключ бэкенда, **НЕ** личный ключ входа на мастер) → `deploy.sh` в конце
  зовёт `install-backend-key.sh`; бэкенд сразу ходит на ноду по SSH. Pubkey попадает в env
  ДВУМЯ путями: (1) `master/node-cmd.sh` инжектит его в сгенерированную команду ноды (сидит
  из `/root/backend_node_key.pub` или `node-deploy-secrets.env`); (2) **ГОЛЫЙ one-liner**
  (`curl … bootstrap.sh | bash`, без node-cmd) — `bootstrap-node.sh.template`, если
  `BACKEND_NODE_PUBKEY` пуст, тянет ПУБЛИЧНЫЙ ключ с мастера (`$BASE_URL/backend_node_key.pub`,
  который кладёт `publish.sh`) и экспортирует. **Так закрыт Bug #4** (нода с голого one-liner
  поднималась без backend-SSH → `PermissionDenied`). Ключ публичный → по HTTPS безопасно
  (forced-command+no-pty бесполезны без приватного ключа из credstore). Мастер без ключа →
  `publish.sh` варнит, нода поднимается без backend-SSH (ключ доставить позже вручную).
  Завести/обновить ключ (переезд) — backend-хелпер
  `siha-billing/scripts/setup_node_ssh_key.sh` (credstore `NODE_SSH_KEY` + раскладка pubkey).
- padding-константы моста (`xPaddingKey=dc`, `xPaddingHeader=X-Cache`,
  `xPaddingMethod=tokenish`, `xPaddingPlacement=queryInHeader`, `mode=packet-up`)
  должны совпадать у клиента и origin-инбаунда; клиент шлёт `uplinkHTTPMethod=
  OPTIONS`, nginx переписывает в POST.

## Подписка через CDN: origin проксирует `/<SUB_PATH>/` на мастер (Часть 2)

Отдельная фича биллинга: URL подписки отдаётся на домене CDN
(`https://<cdn>/<SUB_PATH>/<id>`), CDN фронтит origin-ноду, а origin **проксирует**
этот путь на мастер (`proxy_pass https://<мастер>`). Если CDN заблокируют —
A-запись домена переназначают на мастер напрямую. Шаблон location —
[`nginx/appaz-sub-proxy.conf.example`](nginx/appaz-sub-proxy.conf.example) (вставляется
внутрь `server{443}` в `appaz.conf`, заменить `Ab3xK9m2`→SUB_PATH и домен мастера).
Полный порядок выката (мастер-location, серт-фолбэк, CF, откат) — рунбук биллинга
`docs/runbooks/sub-cdn-host.md` (в корне монорепы). Это **отдельная location, не трогает
VPN-каналы**. **Автоматизировано:** глагол node-agent **`set-sub-proxy`**
`<b64json {sub_path,master,dry_run,remove}>` пишет сниппет + идемпотентный include в
server-блок appaz (ТОЧНО как `make-lifeline`), `nginx -t` + **ОТКАТ** при провале;
`dry_run=true` — только показать, `remove=true` — снять (откат). Бэкенд зовёт через
`core/node_ssh` (verb в whitelist) → `node_orchestrator.push_sub_proxy` → кнопка в карточке
origin админки («Назначить/Снять путь подписки»). Офлайн-тест (fake nginx/systemctl) —
`deploy/tests/test-set-sub-proxy.sh` (dry/live/идемпотентность/откат при nginx-fail/remove).
ENV для теста: `APPAZ_SUB_PROXY_SNIP`, `APPAZ_NGINX_SITE`. Раскатать новый node-agent на
ноды — `publish.sh` + `update-agent-all.sh` (как обычно). Бэкенд по умолчанию выключен
(`SUB_HOST_CDN_ENABLED=false`) — включать ПОСЛЕ живого прогона на ВСЕХ origin + сертов мастера.

## panel-over-443: доступ мастера к панели ноды через её nginx на 443

Биллинг (мастер, в РФ) ходит к панели 3x-ui ноды на ОТДЕЛЬНЫЙ порт (`server.port`, не 443)
по публичному интернету — на дальних нодах (US/FI) этот порт фильтруется → `ConnectTimeout`
при сборке подписки (`fmt: json`). 443 у ноды надёжен (по нему идёт VPN). **SSH-туннель не
годится: ключ бэкенда с `no-port-forwarding`** (харденинг, см. node-agent). Решение — глагол
node-agent **`set-panel-proxy`** `<b64json {proxy_path, allow_ip?, dry_run, remove}>`: добавляет
в server-блок appaz (443) `location /<proxy_path>/`, проксирующий на ЛОКАЛЬНУЮ панель
`127.0.0.1:<webPort>` (порт панели берётся из nginx `$NGX_SITE`: `proxy_pass https://127.0.0.1:<port>`,
который прописал `isolate_panel_behind_nginx` — панель HTTPS, xray-каналы http/сокеты, так что
совпадение однозначно; **фолбэк** — БД 3x-ui `webPort`, затем дефолт 2083. Раньше читали ТОЛЬКО из
БД и на **postgres-нодах** детект типа БД мимо `/etc/x-ui/x-ui.db`-легаси давал `БД 3x-ui недоступна`
→ nginx-путь это чинит, psql/sqlite3 больше не нужны). Мастер
ходит к панели через `https://host:443/<proxy_path>/<base_path>/...`. `proxy_path` — длинный
секрет (16-128 симв.), опц. `allow_ip` → `allow; deny all;` (пускаем только мастер). Сниппет +
идемпотентный include (как `set-sub-proxy`), `nginx -t` + ОТКАТ; dry_run/remove. Глагол в
whitelist (node-agent + `core/node_ssh`). Бэкенд: per-server `servers.panel_proxy_path` +
`PANEL_PROXY_ENABLED` (деф. off) → `xray_api.panel_base_url`; кнопка «proxy панели (443)» в
карточке КАЖДОЙ ноды. Офлайн-тест — `deploy/tests/test-set-panel-proxy.sh` (ENV
`APPAZ_PANEL_PROXY_SNIP`, `APPAZ_NGINX_SITE`, `APPAZ_PANEL_PORT`). Раскатать — `publish.sh` +
`update-agent-all.sh`. `deploy.sh` НЕ трогался (SHA256 без изменений). ⚠️ Панель должна слушать
localhost (`webListen=127.0.0.1`, как делает `isolate_panel_behind_nginx`).

## Бек (egress через IPIP): интернет-выход exit-ноды через другой сервер

Интернет-трафик КЛИЕНТОВ exit-ноды выходит через отдельный **бек-сервер** (чистый IP,
SNAT) — назначение видит IP бека, а не exit'а (анти-блок/репутация egress-IP). VPN-ВХОД
клиентов и управление (SSH/панель) НЕ трогаются, остаются на реальном IP exit'а. Бек и
exit — в ОДНОЙ стойке ДЦ, поэтому IPIP без шифрования приемлем.

Механизм — **kernel-only, БЕЗ правки xray на ноде** (`deploy/setup-egress.sh`):
- **EXIT (`ROLE=via`):** IPIP-туннель до бека + **connmark** (ВХОДЯЩИЕ соединения метятся
  → их ОТВЕТЫ уходят по main-IP) + **policy-route** (fwmark→main; `to <бек>`→main — анти-
  петля инкапсуляции; остальное → таблица через туннель). Всё НОВОЕ исходящее — это и есть
  egress, который xray-freedom эмитит клиентам — уходит в туннель → бек. `rp_filter=2`
  (loose, обязателен для policy-route).
- **БЕК (`ROLE=gw`):** `ip_forward` + MASQUERADE туннель→WAN + FORWARD; **ufw default deny
  incoming**, allow SSH + всё от exit (IPIP=proto4) — лишние порты закрыты. Бек — голый
  шлюз (xray/панель не нужны), только node-agent + IPIP + NAT.

Глаголы node-agent **`egress-gw`** (бек) / **`egress-via`** (exit) — тонкие обёртки над
`setup-egress.sh` (в whitelist node-agent + `core/node_ssh`). Адреса /30 (из `10.201.0.0/16`)
назначает бэкенд детерминированно по exit-id (`node_orchestrator.egress_tunnel_spec`) → один
бек обслуживает много exit'ов без коллизий (свой туннель `siha-egr-<id>` на беке на каждого).
Бэкенд (ноя-2026): бек — **ПОЛЯ на карточке exit** `servers.bek_host`/`bek_ssh_port`/`bek_up_at`
(НЕ отдельная серверная карточка; легаси `back_server_id` дропнут). `push_egress_back` берёт
бек из этих полей (или override из «Привязать бек»/enroll), SSH-ит на бек по host+port через
`_bek_pseudo_server` (поднимает ОБА конца; apply — сперва бек, потом exit; бек не поднялся →
exit НЕ трогаем). В карточке (модалка провижна) — поля host/SSH-порт + «План / Привязать-
Перепривязать / Отвязать». Бек прикрепляется сам при поднятии (`run_back` → enroll-bek) или
вручную. Гейт `EGRESS_BACK_ENABLED` (деф. False → dry-run). Офлайн-тест —
`deploy/tests/test-setup-egress.sh`. Раскатать агент — `publish.sh` + `update-agent-all.sh`.

**Бек-сторона ЧЕРЕЗ exit (`EGRESS_VIA_EXIT_ENABLED`, деф. False, эпик ноя-2026).** IP бека
может быть заблокирован для мастера В ОБЕ стороны (бек — жертвенный egress, его выходной IP
ловят РФ-приложения и блокируют). Тогда `мастер→бек` SSH невозможен. Решение: бек держит не
мастер, а ЕГО exit (exit достаёт бек foreign↔foreign по ПУБЛИЧНОМУ IP — приватного ДЦ-линка у
хостера нет). При флаге `push_egress_back` бек-сторону (`egress-gw`) гонит НЕ напрямую, а через
exit: (1) `install-egress-key` кладёт egress-ПРИВАТНЫЙ ключ на exit (идемпотентно, в audit
redacted); (2) `egress-setup-bek` на exit SSH-ит на бек egress-ключом и прогоняет `egress-gw`
(forced-command на беке → node-agent). exit-сторона (`egress-via`) как прежде (мастер→exit).
⚠️ **АВТО-привязка бека (enroll-bek) зовёт `push_egress_back` в процессе `sihaweb`** (это
`/api/node/*`), а не sihaadmin. Значит `NODE_SSH_KEY` (ключ бэкенда к нодам, credstore) должен
быть загружен И в юнит **sihaweb** (`LoadCredentialEncrypted=NODE_SSH_KEY:/etc/credstore.encrypted/
NODE_SSH_KEY`), иначе `install-egress-key на exit не прошёл: NODE_SSH_KEY не задан` — хотя
админ-кнопки (sihaadmin) работают (боевой кейс ноя-2026). То же для sihaworker@, если egress
когда-то дёрнется из воркера. Это секрет → остаётся в credstore (не business_settings).
Харденинг `no-port-forwarding` цел — exit **выполняет** глагол, не туннелирует. **Egress-ключ
ОДИН на сеть и НЕ хранится отдельным секретом — ДЕРИВИТСЯ из `SERVERS_FERNET_KEY`**
(`siha-billing/stores/egress_key.py`, HKDF-SHA256, детерминированный ed25519): нового credstore-
ключа/CLI/генерации НЕ нужно (просьба владельца «не плодить сущности, всё в админке»). Приватный
мастер сам раздаёт на exit'ы глаголом `install-egress-key` при `push_egress_back`; публичный
ставится на бек. Любой exit рулит любым беком → **смена exit не требует перевыпуска ключей**.
Туннель `siha-egr-<card_id>` привязан к id КАРТОЧКИ, не к VPS → смена VPS на карточке = тот же
туннель, меняется только удалённый конец (новый exit). **Смена exit (бек тот же) работает БЕЗ
доп-кода:** enroll-exit edit у карты с беком уже зовёт `push_egress_back(card_id)` → новый exit
(достижим) перешивает бек на себя. **Всё в админке:** кнопка **«Egress: ключ для бека»** (вкладка
Серверы, `GET /admin/api/egress-key`) показывает строку `authorized_keys` для бека (приватный НЕ
светим). Беку нужен только `node-agent.sh` (из appaz-тарбола) + эта forced-command строка —
бутстрап бека по ссылке (deploy-домен из зарубежных нод) отдельная Фаза, пока вручную/scp.
Деф. False → легаси (мастер→бек напрямую). Чистые `egress_key.*` (тест=бой) +
`node_orchestrator.egress_setup_bek_spec` + `push_egress_back._run_bek_gw`. Offline —
`deploy/tests/test-egress-via-exit.sh`; pytest — `test_egress_key.py`.
**Бутстрап бека по ССЫЛКЕ (бек не достаёт мастер напрямую).** `curl … bootstrap.sh | bash` на
беке напрямую не работает (IP бека заблокирован для мастера). Поднимаем бек ЧЕРЕЗ зарубежные
ноды: заводим **edge-домен `purpose=site`** (`push_edge_site`, A-записи = IP зарубежных нод) —
нода проксирует `/` на мастер с `Host: <edge-домен>`, поэтому на мастере нужен **свой
server-блок** под этот Host. Его авто-генерит `edge_master.sync_master_block` при «Раскатать
живьём» (мастер в целях у site): `location /` → sihaweb (покрывает `/api/node/` enroll/
egress-pubkey) **+ СТАТИЧЕСКИЙ `location /appaz-deploy/`** (bootstrap-тарбол — nginx-alias из
`/var/www/appaz-deploy/`, а НЕ sihaweb; добавляется ТОЛЬКО для `purpose=site`, иначе тарбол ушёл
бы в `location /`→sihaweb и отдал 404 — боевой баг ноя-2026). ⚠️ Серт домена на мастере должен
уже быть («Выпустить серт»). Чистые — `edge_master.deploy_paths`/`deploy_static_location` (тест=
бой). Токену в админке задаём пер-токен **BASE_URL** = `https://<edge>/appaz-deploy` → `publish_env`
проставит `BASE_URL`+`MASTER_API_HOST=<edge>` → бек тянет всё через ноду. **⚠️ Нода-прокси должна ходить на
мастер ПРЯМО, не через egress-туннель** (иначе её запрос к мастеру ушёл бы на заблокированный
бек → круг): `setup-egress ROLE=via` добавляет `ip rule to <master> table main pref 90` (как
анти-петля на бек). ⚠️ **Это ВАЖНО не только для deploy-прокси: у ЛЮБОЙ egress-ноды её исходящее к
мастеру (update-agent, enroll, TG-реле) иначе уйдёт в туннель → на заблокированный бек → таймаут**
(боевой кейс ноя-2026: `update-agent rc=28` на NL-exit с беком). Два источника IP: `MASTER_IPS`
(резолвит `node_orchestrator._master_ips` из `EDGE_MASTER_ADDR`) + **`MASTER_HOSTS`** (хосты
`EDGE_MASTER_ADDR`+`NODE_DEPLOY_BASE_URL`, `_master_hosts`) — их **нода резолвит САМА** (`getent`),
т.к. мастер-резолв мог дать другой/пустой IP. ⚠️ **Боевой баг ноя-2026: apply-ветка `setup-egress.sh`
НЕ ставила эти правила — они были только в `plan_via` (dry-run показ)**, из-за чего живьём master-
direct не работал (регресс — `test-setup-egress.sh` «4b»). **Починка существующей egress-ноды со
старым скриптом (chicken-and-egg: она не скачает новый агент, т.к. download идёт через бек):
«Отвязать бек» → «Обновить агент» (download уже direct) → «Привязать бек живьём» (новый скрипт
ставит правило).** Офлайн — `test-setup-egress.sh` (MASTER_IPS/HOSTS, dry+apply). Нода без бека —
`MASTER_*` не нужны (туннеля нет).

**Диагностика «egress НЕ поднялся» при привязке бека — показывает УПАВШУЮ сторону (фикс ноя-2026).**
`push_egress_back` поднимает СНАЧАЛА бек (`gw`: egress-gw), потом exit (`via`: egress-via). Если бек
ОК, а egress-via на exit упал — раньше `init-server.sh` в bootstrap показывал `gw.msg` («бек настроен
через exit (egress-gw)» — success бека!) и маскировал реальную ошибку exit. Теперь: (а) `push_egress_back`
при провале via кладёт top-level `error`=«egress-via на exit не удался: …»; (б) jq в bootstrap выбирает
именно упавшую сторону — `$e.gw.ok==false` → «бек: …», иначе `$e.via.ok==false` → «exit: …» (⚠️ НЕ
`($e.x.ok // true)`: оператор `//` в jq схлопывает `false`→`true`, проверка сломается — только `== false`).
Чинить сам egress-via на exit → «Привязать бек (живьём)» из карточки exit (бек уже прикреплён, bootstrap
повторять не надо) — покажет реальную причину.

**Идемпотентность egress при ВРУЧНУЮ настроенной ноде (фикс ноя-2026).** Ядро ключует ipip-туннель по
паре **local+remote**, НЕ по имени: если на ноде уже есть туннель к тому же беку (создан вручную или
остаток прошлой попытки) под ДРУГИМ именем — наш `ip tunnel add siha-egress …` падает «File exists», а
следующий `ip link set up` роняет скрипт под `set -e` → `via.ok=false` с невнятным сообщением (боевой
кейс: нода настраивалась вручную → привязка бека падала). Фикс в `setup-egress.sh`: перед созданием
туннеля `strip_conflicting_tunnels` сносит ЛЮБОЙ ipip-туннель с `remote=PEER_IP` (адрес бека), кроме
`tunl0` (remote any) и нашего `$TUN_NAME` (его чистит отдельный `ip link del`); плюс явная ошибка «туннель
не создался (конфликт endpoints / proto-4 запрещён?)» вместо тихого падения. Чистка — на APPLY обеих ролей
(gw/via), НЕ на REMOVE. Тест — `test-setup-egress.sh` «4c».

**Авто-закрытие tmux-сессии установки (`hold-session.sh`, ноя-2026).** После bootstrap сессия висит в
ожидании `close`; забытый tmux мешал следующему bootstrap/привязке бека (боевой кейс). Теперь закрывается
САМА через `HOLD_SESSION_TIMEOUT` сек (деф. 3600=час) без ввода; `close`/Ctrl+C — как раньше; `0`=вечно.
Офлайн — `test-hold-session.sh`.

## Стабилизация сети нод («шумные соседи» хостера, `net-stabilize.sh`, ноя-2026)

Некоторые хостеры (HostVDS) держат ноды в общем L2-сегменте, который заливает neigh-таблицу
чужими `fe80::` ND-анонсами (сотни STALE). При переполнении GC вытесняет запись ШЛЮЗА → нода
теряет default route → IPIP-туннель рвётся, TCP/UDP-сессии клиентов сбрасываются (обрывы ~раз
в час, в т.ч. PUBG). У «чистых» хостеров проблемы нет. Лечение — `deploy/net-stabilize.sh`
(идемпотентно, авто-детект шлюза+MAC, БЕЗ хардкода):
- **пин MAC IPv4-шлюза `nud permanent`** — его НИКОГДА не вытеснит GC (ключевое);
- **neigh-лимиты ОБЕИХ семей** (v4 И v6: `gc_thresh1/2/3`, `gc_stale_time`, `base_reachable`) —
  запас под флуд (`/etc/sysctl.d/99-siha-neigh.conf`). ⚠️ **IPv6-ДРУЖЕСТВЕННО: `accept_ra` НЕ
  трогаем** (деф. — IPv6 остаётся рабочим); опционально `STABILIZE_ACCEPT_RA_OFF=1` на ноде без IPv6;
- **persist boot** — systemd-oneshot `siha-neigh-pin.service` (+ `/usr/local/sbin/siha-neigh-pin.sh`)
  re-пинит шлюз на `network-online` (вместо `@reboot` cron);
- **swap** если нет И RAM ≤ `SWAP_RAM_MAX_MB` (деф. 4096), размер `SWAP_MB` (деф. 2048);
- **ufw-логи off** (мусор в journal от флуда);
- **гигиена логов (шаги 6–8, ноя-2026)** — боевой кейс Riga: `/var/log/nginx/access.log` 13 ГБ →
  диск 100% → PostgreSQL панели PANIC «No space left» → панель не читает БД → мастеру 401, после
  ребута 502. Причина: nginx писал КАЖДЫЙ запрос VPN-каналов (xHTTP packet-up = тысячи запросов в
  минуту на клиента), ротации с `maxsize` не было. Теперь:
  - **(6) access.log — ТОЛЬКО 4xx/5xx**: `map $status $appaz_loggable { ~^[45] 1; default 0; }` +
    `access_log … <формат> if=$appaz_loggable;` (`if=` требует явный формат → сохраняем свой, иначе
    `combined`). ⚠️ `access_log off` НЕ ставить: fail2ban (`nginx-badbots/-tlsjunk/-authabuse`)
    читает этот файл, и его фильтры матчат только 4xx/5xx — 2xx/3xx им не нужны. Правится строка
    `access_log /var/log/nginx/access.log` в `nginx.conf` (бэкап `*.siha-bak.<ts>`, `nginx -t` →
    reload, провал → откат). Уже отфильтрован (`appaz_loggable` в конфиге) → no-op; nginx нет → пропуск;
  - **(7) logrotate** `/etc/logrotate.d/appaz-nginx` (daily, maxsize 100M, rotate 5) — ТОЛЬКО если
    ни один файл в `logrotate.d` не покрывает `/var/log/nginx` (иначе logrotate ругнётся на дубль);
  - **(8) journald ≤ `JOURNAL_MAX`** (деф. 300M, `journald.conf.d/90-siha.conf`; пусто — не трогать).
  Шаблон НОВЫХ нод (`nginx/nginx.conf`, его копирует `deploy.sh`) уже несёт фильтр — `deploy.sh`
  НЕ менялся (SHA256 тот же). DETECT дополнительно отдаёт `nginx_log_filtered`/`nginx_access_mb`/
  `nginx_logrotate`/`disk_use_pct`; нефильтрованный nginx → `needs_stabilize=1`. Отключить шаг 6 —
  `NGINX_LOG_ERRORS_ONLY=0`.
  - **(9) logrotate.timer ВКЛЮЧЁН** — главный корень (аудит ноя-2026): на образах HostVDS таймер
    выключен → НЕ ротировалось НИЧЕГО (nginx access.log 3–17 ГБ на всех exit'ах, syslog 1 ГБ,
    btmp). `masked` → unmask, затем `enable --now`. DETECT: `logrotate_timer`, inactive → `needs=1`;
  - **(10) ротация лога node-agent** `/etc/logrotate.d/appaz-agent` (weekly, rotate 4, maxsize 10M;
    чужая ротация этого файла есть → не дублируем);
  - **(11) rsyslog off** — syslog/kern.log/auth.log лишь копия journald (на USA 1 ГБ syslog от
    warp-svc). Единый журнал — journald ≤300M. ⚠️ Только если fail2ban нет ИЛИ его `[sshd]` на
    `backend = systemd` (наш `jail.local` — да); иначе rsyslog оставляем (бан SSH-перебора ослеп бы).
    Плюс `journald.conf.d/91-siha-nosyslog.conf` `ForwardToSyslog=no` (journald не будит выключенный
    rsyslog через syslog.socket). Вернуть: rm этот файл + `systemctl enable --now rsyslog` + restart
    journald. `RSYSLOG_OFF=0` — не трогать;
  - **(12) apt не хранит .deb** — `apt.conf.d/99-siha-no-deb-cache`
    (`APT::Keep-Downloaded-Packages "false"`, действует и на apt-get) + разовый `apt-get clean`
    (было 200–420 МБ на ноду). На бутстрапе net-stabilize идёт ДО deploy.sh → его установки кэш не
    копят. `APT_NO_CACHE=0` — не трогать;
  - **(13) snapd purge** — на образах VDSina/Ubuntu-cloud snapd стоит с LXD «про запас» (~0.4 ГБ,
    автообновления, фоновый демон); наш стек snap не использует (серты — acme.sh). ⚠️ Защиты (иначе
    пропуск с причиной): в `/var/lib/snapd/snaps` ТОЛЬКО lxd/core*/snapd/bare (certbot и пр. → не
    трогаем), в LXD нет контейнеров/VM, `apt-get -s purge snapd` удаляет лишь snapd
    (+lxd-installer/lxd-agent-loader; `ubuntu-server` и пр. → стоп). После УСПЕШНОГО удаления —
    apt-pin `preferences.d/siha-no-snapd` (Pin-Priority -10: не вернётся зависимостью; snapd нет →
    pin пишется сразу). Бутстрап — синхронно (`DPkg::Lock::Timeout=120`); с кнопки мастера node-agent
    ставит `SNAPD_PURGE_BG=1` → фоном `systemd-run --unit=siha-snapd-purge` (таймаут SSH мастера
    ≤40 с не должен убить dpkg посреди удаления). DETECT: `snapd=installed|absent` → `needs=1`.
    `SNAPD_PURGE=0` — не трогать.
  - **(14) nginx НЕ шлёт `X-Forwarded-For` в локейшны xray** (`NGINX_XFF_XRAY_OFF=0` — не трогать).
    Корень флуда `WARNING - XRAY: common/protocol/http: received "X-Forwarded-For" from 0.0.0.0:0
    but "sockopt.trustedXForwardedFor" is not configured; ignoring it and using the real remote
    address` — тысячи строк в минуту (xhttp = много коротких запросов). По
    [Xray-docs transports/sockopt]: `trustedXForwardedFor` — массив ИМЁН ЗАГОЛОВКОВ; если ни один
    не найден в запросе, xray XFF **игнорирует** и берёт реальный адрес пира (у unix-сокета он и
    есть `0.0.0.0:0`). Т.е. заголовок сейчас не даёт НИЧЕГО, только warning на каждый запрос →
    не шлём его вовсе: `proxy_set_header X-Forwarded-For ""` (пустое значение = nginx не передаёт
    заголовок, в т.ч. присланный самим клиентом — заодно нельзя подделать).
    ⚠️ **Три исключения, их шаг НЕ трогает** (иначе сломает работающее):
    (а) блоки с `X-Siha-Secret-Key` — это обход (`/exit-N`), там XFF **доверен by design**
    (`trustedXForwardedFor:["X-Siha-Secret-Key"]` на from-cdn инбаунде → реальный IP клиента);
    (б) панель `proxy_pass https://127.0.0.1:<port>` — её XFF читает fail2ban (бан перебора
    логина); (в) внешние upstream'ы (заглушка `/access`, sub-proxy на мастер).
    Правятся только блоки с `proxy_pass http://127.0.0.1:` / `http://unix:` / `grpc_pass grpc://`.
    Идемпотентно (повтор — no-op), `nginx -t` + ОТКАТ из бэкапа, dry-run, DETECT-поле
    `nginx_xff_xray=<шт>`. Файлы — `STAB_NGINX_SITE_FILES` (деф. `sites-available/appaz` +
    bridge-сниппеты). Шаблон НОВЫХ нод (`nginx/appaz.conf`) уже несёт пустой XFF в каналах 1–4.
    ⚠️ **Обратный путь (если захочется реальных IP в xray) — НЕ бесплатный:** каждый клиент
    создаётся с `limitIp = DEFAULT_DEVICE_IP_LIMIT` (деф. **1**, `siha-billing/panel/xray_api`).
    Сейчас он инертен — панель видит у всех один адрес `127.0.0.1`/`0.0.0.0`. Включишь доверие
    XFF (`sockopt.trustedXForwardedFor` в шаблоне подключения) — панель начнёт видеть РЕАЛЬНЫЕ
    IP и её IP-лимит заработает: клиент с LTE+WiFi (2 адреса) попадёт под блокировку. Поэтому
    сперва `DEFAULT_DEVICE_IP_LIMIT=0` (или осознанное значение), потом доверие.
  Остаются (нужны): nginx error.log + 4xx/5xx (fail2ban), journald (sshd для fail2ban, ошибки x-ui/
  xray, ядро), логи PostgreSQL, x-ui (3x-ui чистит сам), 3proxy (своя ротация 7 дн) — всё ротируется.
- **Аудит мусора — `deploy/disk-audit.sh` (ТОЛЬКО ЧТЕНИЕ, ноя-2026):** отчёт «что занимает диск»
  (крупные каталоги/файлы >50 МБ, все логи стека: nginx/xray/x-ui/3proxy/node-agent/postgres/
  journald/btmp/fail2ban, их ротация и фильтры, apt-кэш/autoremove/ядра/snap/tmp/бэкапы, размер БД
  панели). Ничего не меняет — статический гард в `tests/test-disk-audit.sh` (нет rm/truncate/
  vacuum/restart/записи в файлы). На ноде: `bash /opt/appaz-vpn/deploy/disk-audit.sh` (git-путь —
  `/opt/vpn-billing/appaz-vpn/deploy/`). Колонки выравниваются по СИМВОЛАМ (`LC_ALL=C.UTF-8` +
  ручной паддинг: `printf %-Ns` считает байты и ломает кириллицу).
Режимы: `DETECT=1` (репорт key=value + `needs_stabilize`), `DRY_RUN=1` (план), `PIN_ONLY=1`
(boot-oneshot). Offline-тест — `deploy/tests/test-net-stabilize.sh` (фейковые ip/sysctl/nginx/…,
шаги 6–8 герметично во временном каталоге: `STAB_NGINX_CONF`/`STAB_LOGROTATE_DIR`/`STAB_JOURNALD_DIR`).

**Где запускается (всё событийно, БЕЗ периодических сканов):**
- **Бутстрап** (`init-server.sh`, ДО ветки роли) — авто для ВСЕХ ролей exit/bridge/бек. У чистого
  хостера — no-op (всё уже ок).
- **С мастера для существующих нод** — кнопка **«Стабилизировать сеть»** (вкладка Серверы) →
  глагол `net-stabilize` по forced-command SSH на все exit + **каскадом на их беки через exit**
  (`net-stabilize-bek`, egress-ключ). Требует `NODE_SSH_ENABLED` + свежий агент.
- **Бек — ТОЛЬКО через exit** (IP бека заблокирован для мастера напрямую): глаголы НА EXIT
  `net-stabilize-bek` / `update-agent-bek` (ssh на бек egress-ключом, host-key НЕ пинним — бек
  переустанавливаем; хелпер `bek_ssh_run`/`bek_json`). В карточке бека — «Обновить агент бека /
  Сеть бека (план/живьём)».
- **Релей через ДРУГОЙ exit**: egress-ключ универсален (деривится из `SERVERS_FERNET_KEY`) → если
  назначенный exit недоступен (а менять exit надо, но сперва обновить агент), впиши id **релейного
  exit** в карточке бека — операция пойдёт через него.
- **Обновление агента бека — РЕЛЕЙ БАЙТОВ (ноя-2026), БЕЗ HTTP.** Раньше `update-agent-bek` слал
  беку `update-agent <deploy-URL>` и бек ТЯНУЛ тарбол HTTP'ом — цепочка флапала (ConnectionRefused/
  таймаут >60с: у egress-ноды её же трафик к мастеру шёл через бек-туннель; плюс бек-download мог
  зависнуть). Теперь exit **упаковывает СВОЙ `deploy/`** (`tar czf - -C $SCRIPT_DIR . | base64`) и
  пайпит беку на stdin глагол **`recv-agent`** (egress-ключ, `recv-agent` распаковывает blob в
  `$SCRIPT_DIR` /tmp-копией, как `update-agent`). Бек в HTTP НЕ ходит → `NODE_BEK_DEPLOY_BASE_URL`
  больше НЕ нужен (легаси, инертен). ⚠️ exit отдаёт СВОЙ агент → exit должен быть свежим: каскад
  «Обновить агент» обновляет exit ПЕРЕД беком; одиночная кнопка бека — сперва обнови агент exit.
  `recv-agent` — глагол exit→бек (НЕ в master-whitelist `core/node_ssh`). Тест —
  `deploy/tests/test-egress-via-exit.sh` (update-agent-bek bytes + recv-agent).
- **«Обновить агент» КАСКАДИТ на беки** (`update-agent-bek` через их exit; релей байтов, см. выше).
Чистое ядро — `node_orchestrator.beks_from_servers`/`net_stabilize_spec` (тест=бой). `deploy.sh`
НЕ трогался → SHA256 без изменений (всё в `net-stabilize.sh`/`node-agent.sh`/`init-server.sh`).

## Правка deploy.sh → обязательно пересчитать SHA256

`bootstrap.sh` проверяет целостность `deploy/deploy.sh` по
`deploy/deploy.sh.sha256` и **отказывается запускать при несовпадении**.
Любое изменение `deploy/deploy.sh` требует регенерации хеша в том же
коммите:

```bash
sha256sum deploy/deploy.sh | awk '{print $1}' > deploy/deploy.sh.sha256
git commit -am 'update deploy.sh + hash'
```

Забыл пересчитать — установка на новом сервере упадёт на шаге проверки
целостности. Пути относительны `appaz-vpn/` — запускай `sha256sum` из
этого подкаталога.

## Секреты — НИКОГДА не коммитить

- Реальные креды (Cloudflare token, пароли 3proxy/3x-ui, ключи, БД)
  в репо не попадают. Локальный `.gitignore` этой папки закрывает
  `*.key`, `*.pem`, `*.crt`, `*.p12`, `*.pfx`, `*.db`, `.env*`,
  `secrets/`, `**/secrets.json`, `**/credentials.json`,
  `docs/05-secrets.md`.
- **Не удаляй `appaz-vpn/.gitignore`** — корневой `.gitignore` монорепы
  паттерны `*.key/*.pem/*.crt` и `secrets*` НЕ покрывает, только этот
  файл защищает от утечки SSL-ключей.
- В репо коммитим только шаблоны: `docs/05-secrets-template.md`,
  `proxy/3proxy.cfg.template`. Реальные значения — на сервере
  (`/etc/x-ui/install-result.env`, mode 600).
- Мастер-кеш `node-cmd.sh`: CF-токены (по зонам) + TG-креды в root-only
  `/etc/appaz/node-deploy-secrets.env` (вне git и вне раздачи). На ноду
  секреты едут только внутри сгенерированной команды (через SSH-сессию),
  никогда не через публичный тарбол.

## Установка: приватный репо через PAT (рекомендуется)

Монорепа `vpn-billing` содержит бэкенд биллинга — держи её приватной.
Штатный путь установки (см. `README.md` → «Рекомендуемый путь»):

```bash
git clone --filter=blob:none --no-checkout \
  https://<PAT>@github.com/MuhammadAmadi/vpn-billing.git /opt/vpn-billing
cd /opt/vpn-billing && git sparse-checkout set --no-cone appaz-vpn && git checkout
cd appaz-vpn && bash deploy/deploy.sh
```

Публичный one-liner (`curl … | bash`) оставлен как «быстрый путь», но он
тянет raw/clone **без токена** → на время установки публичной становится
вся монорепа. Используй его только осознанно.

## Конвенции

- Bash-скрипты: `set -euo pipefail`, вопросы wizard'а читаются с
  `/dev/tty` (чтобы работать в `curl | bash`). Общие helper'ы —
  `deploy/lib/notify.sh`, `deploy/lib/report.sh`. Исключение —
  `init-server.sh`: `set -uo pipefail` **без -e** (интерактив, ошибки ловит сам).
- 3x-ui за nginx: изоляция панели пишет `proxy_pass https://127.0.0.1:PANEL`,
  поэтому на шаге SSL установщика 3x-ui нужен вариант **3) Custom SSL** с путями
  `/etc/ssl/private/{cert.crt,private.key}`. НЕ меняй подсказку на «4) Skip SSL»
  — панель отдаст http, а nginx ждёт https → 502.
- Подсказки, ссылающиеся на меню установщика 3x-ui (`Custom SSL Certificate`,
  `Panel Port`, `Install locally`), оставляй по-английски — иначе не совпадут с
  тем, что видно в самом 3x-ui (он, acme.sh, apt — не наши, их вывод не переводим).
- Значимые изменения фиксируй в `notes/CHANGELOG.md`.
- Весь вывод наших скриптов — на русском (ответы латиницей, y/n).
