"""JSON-подписка (Xray full-config) для тарифов с sub_format='json'.

Клиенту отдаётся массив полных Xray-конфигов — по одному «контейнеру» на
назначенный сервер (клиент видит «Нидерланды», «Рига»…), внутри — все
подключения сервера (ws/reality/hysteria) как outbounds, между которыми
`burstObservatory` + `leastLoad`-балансировщик выбирают лучшее. HTTP-пинг в
observatory — намеренно (показывает меньший пинг).

Структура выверена по РАБОЧЕМУ шаблону провайдера (HAPP/INCY/v2raytun — форк
xray-core). Важное:
  • hysteria — это `protocol:"hysteria"` + `network:"hysteria"` +
    `hysteriaSettings.version:2` + `finalmask.udp[].salamander` (обфускация).
    НЕ `hysteria2` (такого транспорта в ядре нет — «unknown transport protocol»).
  • vless — стандартный vnext (работает во всех трёх клиентах).
  • Первый proxy-outbound получает tag = display_name (INCY берёт имя сервера
    из него); остальные — короткие ASCII-теги без пересечения по префиксу
    (иначе observatory INCY пингует только первый).

Источник outbound'ов — готовые подписочные URI (override'ы host/domain/
url_params/port-hop уже применены в xray_api), парсим в структуру.
"""
from __future__ import annotations

import copy
import json
import logging
import urllib.parse
from collections import Counter
from pathlib import Path

from core import config

log = logging.getLogger(__name__)

# core/routing.json — тот же файл, что уходит HAPP-клиентам в plain-подписке
# (api/web.py::ROUTING_PATH). Fail-soft: нет файла/битый JSON → JSON-подписка
# строится с прежним встроенным routing/dns (см. build_profile).
_ROUTING_PATH = Path(__file__).resolve().parent.parent / "core" / "routing.json"
# РФ-direct литералы ТОЛЬКО для desktop-vanilla (sing-box без geoip:ru) — см.
# load_ru_direct / merge_ru_direct. Реальный core/ru_direct.json в git не коммитим
# (правится через админку), фолбэк на .example в репе.
_RU_DIRECT_PATH = Path(__file__).resolve().parent.parent / "core" / "ru_direct.json"
_RU_DIRECT_EXAMPLE = _RU_DIRECT_PATH.parent / "ru_direct.json.example"

# Глобальный оверрайд скелета JSON-контейнера (Админка → Файлы → container.json,
# hot-reload; в git только .example). Deep-merge поверх авто-сборки, ТОЛЬКО по
# whitelist (_CONTAINER_OVERRIDE_KEYS) — авто-части (outbounds/dns/routing/
# observatory/remarks) защищены. См. load_container_override / apply_container_override.
_CONTAINER_PATH = _RU_DIRECT_PATH.parent / "container.json"

# FakeDNS pool — стандартный диапазон xray (198.18/15, «TEST-NET»). Хост-система
# эти адреса никогда не увидит наружу: они живут только внутри клиента, между
# fakedns-сервером и sniffing'ом, который резолвит их обратно в реальный домен.
_FAKEDNS_POOL = [{"ipPool": "198.18.0.0/15", "poolSize": 65535}]

# Подпись под именем сервера (meta.serverDescription) — брендовый субтайтл.
from stores import project_settings as _project

# ── Косметический decoy VLESS-TCP-REALITY ──
# Клиент берёт имя контейнера из тега первого outbound'а, а бейдж протокола —
# из его типа. Чтобы бейдж всегда показывал «VLESS TCP REALITY» (даже если
# реального reality-подключения в контейнере нет), ставим первым фейковый
# reality-outbound. Он НЕ входит в observatory/балансировщик — никогда не
# выбирается для трафика (весь tcp,udp уходит на balancer из реальных тегов,
# у balancer'а fallbackTag), поэтому его параметры не обязаны быть рабочими.
#   • publicKey — валидный x25519 (base64url, 43 симв.): иначе клиент отвергает
#     ВЕСЬ конфиг (как было с некорректным hysteria2).
#   • Адрес — 127.0.0.1 (НЕ реальный сервер и НЕ внешний домен): клиенты, что
#     пингуют каждый outbound (HAPP/v2raytun), получают мгновенный refused и
#     показывают decoy как нерабочий (n/a) — без коннекта наружу и без спама
#     «REALITY: received real certificate». serverName оставляем доменным, он
#     идёт только в бейдж/SNI и наружу не ходит.
_DECOY_PBK = "CwJU9favovi6RrjrIkojxYoWWANf-6FLyT-zgvajudo"
_DECOY_ADDR = "127.0.0.1"
_DECOY_SNI = "www.microsoft.com"
_DECOY_UUID = "00000000-0000-0000-0000-000000000000"

# Ping через HTTP (не https) — намеренно: клиент показывает меньший пинг.
# Адрес зонда — hot-reload флаг SUB_JSON_PING_URL (админка), дефолт ниже (gstatic).
_PING_URL_DEFAULT = "http://www.gstatic.com/generate_204"
# Статические поля pingConfig; destination/connectivity инжектятся из _ping_url()
# на сборке (hot-reload). Раньше destination/connectivity были захардкожены cp.cloudflare.
_OBS_PING = {
    "interval": "5m",
    "timeout": "5s",
    "sampling": 3,
}


def _ping_url() -> str:
    """Адрес HTTP-зонда observatory (generate_204). Hot-reload из
    config.SUB_JSON_PING_URL; пусто → отказоустойчивый дефолт (gstatic). Чистая."""
    return (getattr(config, "SUB_JSON_PING_URL", "") or "").strip() or _PING_URL_DEFAULT
# leastLoad + корзины 500/1000/4000 — как в рабочем шаблоне провайдера: балансер
# группирует outbound'ы по RTT-корзинам и берёт наименее нагруженный из быстрых.
# Мёртвые (observatory видит недоступными) fallbackTag исключает автоматически.
_BAL_STRATEGY = {
    "type": "leastLoad",
    "settings": {
        "expected": 1,
        "maxRTT": "4000ms",
        "tolerance": 0.5,
        "baselines": ["500ms", "1000ms", "4000ms"],
    },
}


def _observatory_interval(client_kind: str, ov: dict | None = None) -> str:
    """Интервал пинга observatory по типу клиента. HAPP получает отдельный
    (короткий) интервал: он медленнее INCY детектит мёртвый outbound и
    перекидывает трафик, поэтому частый пинг = быстрый failover (idle-обрывы
    HAPP раз в N дней). Пустое значение любого флага → фолбэк на общий, а тот
    пустой → жёсткий дефолт '5m' (чтобы observatory не получил пустой interval).

    ov (пулы v2) — пер-пул override {observatory_interval, observatory_interval_happ};
    None/пусто → глобальный конфиг (полный паритет)."""
    ov = ov or {}
    common = (ov.get("observatory_interval") or config.SUB_JSON_OBSERVATORY_INTERVAL or "").strip() or "5m"
    if client_kind == "happ":
        return (ov.get("observatory_interval_happ") or config.SUB_JSON_OBSERVATORY_INTERVAL_HAPP or "").strip() or common
    return common


def _observatory_timeout(ov: dict | None = None) -> str:
    """Таймаут ОДНОГО ping-зонда observatory (burstObservatory.pingConfig.timeout):
    сколько ждать ответа, прежде чем счесть outbound недоступным. Пер-пул override
    `observatory_timeout` → глобальный `SUB_JSON_OBSERVATORY_TIMEOUT` → жёсткий
    дефолт '5s'. Единый для всех клиентов (в отличие от интервала — у HAPP свой).
    Применяется ТОЛЬКО к burstObservatory (leastLoad/random/roundRobin);
    классический observatory (leastPing) поля timeout не имеет. Чистая."""
    ov = ov or {}
    return (ov.get("observatory_timeout") or config.SUB_JSON_OBSERVATORY_TIMEOUT or "").strip() or "5s"


def _balancer_setup(real_tags: list[str], interval: str,
                    ov: dict | None = None) -> tuple[str, dict, dict]:
    """Пара (observatory-тип, observatory-конфиг, strategy) по
    config.SUB_JSON_BALANCER_STRATEGY. КРИТИЧНО: стратегия и observatory ходят
    парой — leastLoad читает burstObservatory, leastPing — КЛАССИЧЕСКИЙ
    observatory. Их нельзя мешать (leastPing без observatory = конфиг не
    поднимается, был тайм-аут/«неизвестный тип контента»).
      • leastLoad (дефолт) → ("burstObservatory", pingConfig, корзины);
      • leastPing         → ("observatory", probeUrl/Interval, {"type":"leastPing"});
      • random/roundRobin → burstObservatory + {"type": …} (пинг не обязателен, но
        пусть будет для fallbackTag-исключения мёртвых);
      • неизвестное       → фолбэк на leastLoad.
    Применяется ко ВСЕМ клиентам (INCY/HAPP/v2raytun) — единый балансер подписки."""
    purl = _ping_url()
    ov = ov or {}
    # interval и timeout инжектятся поверх статики _OBS_PING (оба конфигурируемы:
    # пер-пул override → глобальный флаг → дефолт). timeout — только у burst.
    burst = {"subjectSelector": list(real_tags),
             "pingConfig": {"destination": purl, "connectivity": purl,
                            **_OBS_PING, "interval": interval,
                            "timeout": _observatory_timeout(ov)}}
    t = (ov.get("balancer_strategy") or config.SUB_JSON_BALANCER_STRATEGY
         or "leastLoad").strip().lower()
    if t == "leastping":
        obs = {"subjectSelector": list(real_tags), "probeUrl": purl,
               "probeInterval": interval, "enableConcurrency": True}
        return "observatory", obs, {"type": "leastPing"}
    if t in ("random", "roundrobin"):
        canon = "random" if t == "random" else "roundRobin"
        return "burstObservatory", burst, {"type": canon}
    return "burstObservatory", burst, copy.deepcopy(_BAL_STRATEGY)
# Входы: mixed (SOCKS/HTTP) на 10808 + http на 10809 — точки входа клиента.
# sniffing.routeOnly=false — ЯВНО: sniffer подменяет адрес соединения на
# распознанный домен, и outbound РЕ-резолвит его через DNS туннеля (чистые IP,
# доменные правила ноды типа AI→WARP срабатывают). routeOnly=true (глобальный
# тумблер INCY «Маршрутизация по домену», по умолчанию ВКЛ) оставлял клиентский
# IP → резолв шёл мимо туннеля (РФ-DNS) → сервер был мёртв на ЛЮБОМ транспорте
# (симптом: на INCY работал только один сервер, остальные не поднимались).
# xray-дефолт и так false (HAPP/v2raytun так работают) — пишем явно, чтобы
# перебить глобальный тумблер INCY из подписки, а не руками у юзера.
_INBOUNDS = [
    # ОДИН mixed-инбаунд (socks+http на одном порту) достаточен — отдельный http-in
    # (10809) убран как лишний listener (разгрузка клиента). udp:true для QUIC/DNS.
    {"tag": "mixed-in", "protocol": "mixed", "port": 10808, "listen": "127.0.0.1",
     "settings": {"udp": True}, "sniffing": {"enabled": True, "routeOnly": False,
                                             "destOverride": ["http", "tls", "quic"]}},
]


def inbounds_for(client_kind: str) -> list[dict]:
    """Локальные inbound'ы JSON-контейнера по типу клиента (чистая функция).

    • Форки INCY/HAPP — отдаём `_INBOUNDS` (mixed на 127.0.0.1:10808): они
      импортируют ПОЛНЫЙ конфиг и обслуживают его inbound сами в TUN (на iOS/
      Android порт на ОС-уровне не биндится → конфликта нет), и нам нужны именно
      НАШИ `sniffing.routeOnly=false`/fakedns-настройки на этом inbound'е
      (см. комментарий к `_INBOUNDS`).

    • Vanilla xray (v2raytun/generic, в т.ч. ДЕСКТОП — Windows/macOS/Linux) —
      отдаём ПУСТОЙ список. Такой клиент сам поднимает свой локальный SOCKS/HTTP-
      слушатель на 127.0.0.1:10808 независимо от подписки; если наш контейнер
      ТОЖЕ объявит inbound на 10808 — на десктопе это второй bind того же порта →
      xray падает «bind: Only one usage of each socket address» и соединение не
      поднимается. На Android тот же клиент работает через TUN, второго bind нет —
      отсюда «на телефоне работает, на ПК ошибка». Плюс в подписке-МАССИВЕ каждый
      элемент нёс бы свой 10808 → при слиянии в один процесс те же грабли.
      Пустой `inbounds` безопасен: vanilla-клиент вклеивает конфиг в свой рантайм-
      шаблон с собственным inbound (как и INCY добавляет mixed:10808 при его
      отсутствии — docs/apps/incy/full-xray-config.md §Inbound'ы)."""
    if client_kind in ("incy", "happ"):
        return copy.deepcopy(_INBOUNDS)
    return []


# DNS: наличие dns.servers → INCY сам добавляет direct-правило против цикла
# observatory↔DNS; UseIP + AsIs достаточно для остальных.
_DNS = {"queryStrategy": "UseIP", "servers": ["8.8.8.8"]}
_POLICY = {
    # level "0" — применяется ко ВСЕМ соединениям (у нас нигде нет userLevel; policy на
    # level "8" раньше была МЁРТВОЙ — не применялась). bufferSize 16KB — легче по RAM на
    # слабых устройствах (телефон/HAPP, много packet-up-соединений); на очень быстрых
    # линках может чуть срезать пик — поднять при просадке. handshake 10с — терпимее к
    # медленному packet-up-рукопожатию под ТСПУ. uplinkOnly/downlinkOnly 0 = xray-дефолты
    # (2/5), безопасно для видео (полузакрытые соединения не рвутся рано, как было при 1/1).
    "levels": {"0": {"bufferSize": 16, "connIdle": 300, "handshake": 10,
                     "uplinkOnly": 0, "downlinkOnly": 0}},
    # system.stats* нужны ТОЛЬКО при SUB_JSON_CLIENT_STATS=ON; при OFF (дефолт) весь
    # `system` удаляет _policy() (стат-движок не нужен — клиента не грузим).
    "system": {"statsOutboundUplink": True, "statsOutboundDownlink": True},
}


def _policy(ov: dict | None = None) -> dict:
    """policy для JSON-контейнера на level "0" (единственный применяемый — у нас
    нигде нет userLevel). По умолчанию `uplinkOnly=downlinkOnly=0` = xray-дефолты
    (2/5), полузакрытые соединения (видео: даунлинк льёт, аплинк молчит) не рвутся
    рано. `SUB_JSON_POLICY_RELAX` подставляет config-значения
    (`SUB_JSON_POLICY_UPLINK_ONLY`/`SUB_JSON_POLICY_DOWNLINK_ONLY`) — оставлен для
    ручного тюнинга, дефолт OFF. `bufferSize`(16KB)/`connIdle`(300)/`handshake`(10)
    не трогаем.

    ov (пулы v2) — пер-пул {policy_uplink_only, policy_downlink_only}: если
    заданы (не None) — применяем ИХ напрямую (минуя флаг RELAX); иначе — прежняя
    логика по SUB_JSON_POLICY_RELAX. None → полный паритет."""
    pol = copy.deepcopy(_POLICY)
    ov = ov or {}
    up = ov.get("policy_uplink_only")
    dn = ov.get("policy_downlink_only")
    if up is not None or dn is not None:
        lvl = pol["levels"]["0"]
        if up is not None:
            lvl["uplinkOnly"] = up
        if dn is not None:
            lvl["downlinkOnly"] = dn
    elif config.SUB_JSON_POLICY_RELAX:
        lvl = pol["levels"]["0"]
        lvl["uplinkOnly"] = config.SUB_JSON_POLICY_UPLINK_ONLY
        lvl["downlinkOnly"] = config.SUB_JSON_POLICY_DOWNLINK_ONLY
    # policy.system держит ТОЛЬКО stats-флаги — без движка stats (SUB_JSON_CLIENT_STATS
    # OFF, дефолт) они лишние и включают сбор счётчиков на клиенте: убираем весь
    # `system`, оставляя только `levels` (тайминги соединений). ON → stats-флаги как были.
    if not getattr(config, "SUB_JSON_CLIENT_STATS", False):
        pol.pop("system", None)
    return pol


def _q1(qs: dict, key: str, default: str = "") -> str:
    """Первое значение query-параметра (parse_qs отдаёт списки)."""
    v = qs.get(key)
    return v[0] if v else default


# ─── HAPP routing.json → Xray (routing/dns/fakedns) ──────────────────────────
# HAPP-формат (core/routing.json) — плоский список сайтов/IP по трём корзинам
# (Proxy/Direct/Block) + пара DNS-серверов + флаг FakeDNS. Клиенты HAPP/INCY
# читают этот файл нативно (см. api/web.py — happ://routing/onadd/…). Vanilla
# Xray формат не знает и в plain-подписке правила не применяются вовсе.
#
# Здесь тот же файл транслируется в Xray-разделы (routing.rules, dns.servers,
# fakedns) — так JSON-подписка на любом Xray-клиенте (v2raytun/generic и всё,
# что понимает full-config) начинает уважать те же правила, что и HAPP.

def _is_true(v) -> bool:
    """HAPP хранит булевы как строки ('true'/'false'). Единый истинный парсер."""
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes")
    return False


def _routing_path_for(ref: str | None) -> Path:
    """Путь к routing-файлу пула. ref → core/routing_<ref>.json (если есть),
    иначе общий core/routing.json. Пер-пул мультифайл routing (пулы v2):
    NULL/пусто/нет файла → общий routing.json (полный паритет)."""
    ref = (ref or "").strip()
    if ref:
        cand = _ROUTING_PATH.parent / f"routing_{ref}.json"
        if cand.exists():
            return cand
    return _ROUTING_PATH


def load_routing_config(ref: str | None = None) -> dict | None:
    """Прочитать routing-файл (core/routing.json или per-pool routing_<ref>.json).
    None если файла нет или JSON битый — JSON-подписка тогда собирается со
    встроенным routing (как раньше). ref по умолчанию None → общий файл (паритет)."""
    path = _routing_path_for(ref)
    try:
        if not path.exists():
            return None
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            log.warning("%s: ожидался объект, получено %s", path.name, type(data).__name__)
            return None
        return data
    except Exception as e:
        log.warning("%s: не смог прочитать — %s (JSON-подписка без правил)", path.name, e)
        return None


def routing_with_last_updated(hr: dict | None, ts: int) -> dict | None:
    """Проставить `LastUpdated` (unix) в HAPP/INCY-профиль маршрутизации. ЧИСТАЯ (тест=бой).

    Зачем: по этому полю клиент решает, перекачивать ли geoip.dat/geosite.dat
    («скачивание начнётся, если новая дата позже текущей» — docs/apps/happ/
    routing.md; у INCY это фолбэк, когда нет `<file>.sha256`). Без него мы НЕ
    могли ни попросить клиента обновить базы, ни сказать, что они не менялись.
    `ts` — mtime гео-файлов на мастере, т.е. метка меняется РОВНО когда базы
    действительно обновились (прогон скрипта не трогает файл с тем же хешем).

    Уже заданный владельцем непустой `LastUpdated` НЕ перетираем (его правка
    важнее). `ts<=0` / не-dict / пусто → отдаём вход как есть (прежнее тело)."""
    if not isinstance(hr, dict) or not hr or ts <= 0:
        return hr
    cur = hr.get("LastUpdated")
    if cur is not None and str(cur).strip() not in ("", "0"):
        return hr
    out = dict(hr)
    out["LastUpdated"] = str(int(ts))
    return out


def bypass_routing_config(happ_routing: dict | None, ref: str | None) -> dict | None:
    """Routing-набор для контейнеров ОБХОДА (АВТО-дубли / СВОБОДА / origin-CDN /
    «Тестирование»). ЧИСТАЯ по сигнатуре (файл читает load_routing_config).

    `ref` (BYPASS_ROUTING_REF) → `core/routing_<ref>.json`; пусто / файла нет /
    битый JSON → отдаём `happ_routing` как есть (полный паритет, обход идёт на
    общих правилах). Смысл — развести правила: напр. `geosite:category-googleplay`
    в direct у ОБЫЧНЫХ контейнеров, но не у обхода (там всё через туннель).
    """
    ref = (ref or "").strip()
    if not ref:
        return happ_routing
    return load_routing_config(ref) or happ_routing


def _dns_addr(kind: str, domain: str, ip: str) -> str:
    """HAPP-DNS запись → адрес для Xray dns.servers.

    DoH → возвращаем URL (Xray его понимает как HTTPS-транспорт);
    DoT/пусто/что угодно — берём domain (если задан), иначе IP."""
    domain = (domain or "").strip()
    ip = (ip or "").strip()
    kind = (kind or "").strip().lower()
    if kind == "doh" and domain:
        return domain
    return domain or ip


def _fallback_addrs(items) -> list[str]:
    """Резервные DNS-резолверы (fallback-цепочка) → список адресов для xray
    dns.servers. Каждый элемент — DoH-URL (строка) ИЛИ {type,domain,ip} (как
    основной DNS). Пустые/битые отбрасываются. Порядок сохраняется — xray
    пробует серверы по нему, это и есть отказоустойчивость. Чистая."""
    out: list[str] = []
    for it in (items or []):
        if isinstance(it, str):
            addr = it.strip()
        elif isinstance(it, dict):
            addr = _dns_addr(it.get("type"), it.get("domain"), it.get("ip"))
        else:
            addr = ""
        if addr:
            out.append(addr)
    return out


def _happ_to_xray_dns(hr: dict) -> dict | None:
    """HAPP DNS-блок → Xray `dns` config. None если ни один DNS не задан.

    Логика: ProxySites — на Remote с ПРИОРИТЕТОМ (раньше Domestic), иначе
    .ru-домен из ProxySites (напр. заблокированный РКН seasonvar.ru) матчит
    широкий `domain:ru` у Domestic, уходит на РФ-резолвер и цензурируется
    (NXDOMAIN) → сайт не резолвится вообще; Remote — дефолт (всё, что не попало
    в правила); Domestic — для DirectSites (skipFallback, чтобы не спрашивать
    Remote при NXDOMAIN на локальный домен). DnsHosts → dns.hosts (нужно чтобы
    сам домен DoH-сервера резолвился без запроса — иначе куриное-яичная петля).

    Отказоустойчивость: `RemoteDNSFallbacks`/`DomesticDNSFallbacks` (списки
    DoH-URL или {type,domain,ip}) добавляются ПОСЛЕ основного соответствующего
    резолвера — xray пробует их по порядку, если основной не ответил. Хосты
    резервных DoH-серверов тоже должны быть в `DnsHosts` (иначе петля резолва)."""
    remote = _dns_addr(hr.get("RemoteDNSType"), hr.get("RemoteDNSDomain"), hr.get("RemoteDNSIP"))
    domestic = _dns_addr(hr.get("DomesticDNSType"), hr.get("DomesticDNSDomain"), hr.get("DomesticDNSIP"))
    direct_sites = list(hr.get("DirectSites") or [])
    hosts = dict(hr.get("DnsHosts") or {})
    # expectIPs для Domestic (напр. ["geoip:ru"]): ответ РФ-резолвера принимается,
    # только если IP из ожидаемого набора — отсекает подмену/отравление. Опционально.
    expect_ips = [s for s in (hr.get("DomesticDNSExpectIPs") or [])
                  if isinstance(s, str) and s.strip()]
    # Основной + резервы, в порядке приоритета.
    remotes = ([remote] if remote else []) + _fallback_addrs(hr.get("RemoteDNSFallbacks"))
    domestics = ([domestic] if domestic else []) + _fallback_addrs(hr.get("DomesticDNSFallbacks"))

    servers: list = []
    proxy_sites = [s for s in (hr.get("ProxySites") or []) if s]
    # ProxySites — РАНЬШЕ Domestic, на Remote-резолвер. Иначе .ru-домен из ProxySites
    # (напр. заблокированный РКН seasonvar.ru/rutracker.org) матчит широкий `domain:ru`
    # у Domestic, уходит на РФ-резолвер и цензурируется (NXDOMAIN) → сайт не резолвится.
    # Гейт `domestics and direct_sites`: пересечение возможно только когда Domestic
    # вообще скоуплен доменами (без него bare-Remote и так ловит всё — вывод прежний).
    # Без skipFallback: при сбое пусть падает на bare-Remote в конце, а не на Domestic.
    if remotes and proxy_sites and domestics and direct_sites:
        for addr in remotes:
            servers.append({"address": addr, "domains": proxy_sites})
    # Domestic (RU/DirectSites) — следом, каждый skipFallback; резервы тем же порядком.
    if domestics and direct_sites:
        for addr in domestics:
            entry = {"address": addr, "domains": direct_sites, "skipFallback": True}
            if expect_ips:
                entry["expectIPs"] = expect_ips
            servers.append(entry)
    # Remote (прокси, дефолт) — основной + резервы (bare, xray пробует по порядку).
    if remotes:
        servers.extend(remotes)
    elif domestics and not servers:
        servers.append(domestics[0])

    if not servers and not hosts:
        return None

    # queryStrategy: routing.json QueryStrategy (UseIP|UseIPv4|UseIPv6) → дефолт UseIP.
    qs = (hr.get("QueryStrategy") or "").strip() or "UseIP"
    dns_cfg: dict = {"queryStrategy": qs}
    if servers:
        dns_cfg["servers"] = servers
    if hosts:
        dns_cfg["hosts"] = hosts
    # Отказоустойчивость/скорость DNS — булевы флаги из routing.json, только если заданы
    # (иначе поле не добавляем → паритет со старым выводом). serveStale — отдавать
    # протухший кэш при недоступном резолвере; enableParallelQuery — параллельный опрос;
    # disableFallbackIfMatch — не течь на Remote, если сработало domains-правило.
    for key, out in (("DnsServeStale", "serveStale"),
                     ("DnsEnableParallelQuery", "enableParallelQuery"),
                     ("DnsDisableFallback", "disableFallback"),
                     ("DnsDisableFallbackIfMatch", "disableFallbackIfMatch")):
        if hr.get(key) is not None and str(hr.get(key)).strip() != "":
            dns_cfg[out] = _is_true(hr.get(key))
    return dns_cfg


def _happ_to_xray_rules(hr: dict) -> list[dict]:
    """HAPP-корзины → массив Xray routing.rules БЕЗ финального balancer-правила.

    Порядок важен — первое совпавшее правило выигрывает (Xray читает сверху
    вниз): Block → Proxy → Direct. Proxy ПЕРЕД Direct — потому что конкретное
    ProxySites-правило обязано перебивать широкий DirectSites: в Xray `domain:X`
    матчит X и все `*.X`, поэтому `domain:ru` (DirectSites) ловит и `seasonvar.ru`;
    если ProxySites стоит ниже, `domain:seasonvar.ru` не срабатывает и сайт
    утекает в директ. Смысл ProxySites — как раз вернуть частный домен в прокси
    поверх широкого direct-правила.

    ⚠️ ВСЕ доменные правила идут ВЫШЕ всех IP-правил (ноя-2026). При
    `DomainStrategy=IPOnDemand` xray резолвит домен ровно в тот момент, когда
    доходит до правила с полем `ip`; если IP-правило стоит раньше доменного,
    каждое соединение тянет лишний DNS-запрос, хотя решение по имени уже
    известно. Для `AsIs`/`IPIfNonMatch` перестановка — поведенческий no-op
    (в первом проходе IP-правила по домену не матчатся, во втором участвуют
    только они), поэтому менять `DomainStrategy` можно независимо.
    ⚠️ Цена: `BlockIp` теперь НИЖЕ `DirectSites` — домен из DirectSites,
    резолвящийся в заблокированный IP, пойдёт в direct, а не в block (блок по
    ИМЕНИ для этого есть в BlockSites)."""
    rules: list[dict] = []

    def _add(field: str, values: list, tag_key: str, tag_val: str):
        vals = [v for v in (values or []) if v]
        if vals:
            rules.append({"type": "field", field: vals, tag_key: tag_val})

    quic = bool(config.SUB_JSON_BLOCK_QUIC)
    # ── ДОМЕННЫЕ правила (решаются без DNS) ─────────────────────────────────
    _add("domain", hr.get("BlockSites"), "outboundTag", "block")
    # QUIC-глушилка для ПРОКСИРУЕМЫХ доменов ДО их balancer-правила: QUIC (UDP/443)
    # к этим доменам блокируем → приложение падает на TCP (ws/grpc) через туннель →
    # выход в нужной локации. Иначе форк-клиент (INCY) пускал QUIC мимо туннеля и
    # Google/Gemini видел реальный IP («недоступно в вашей стране»). Направление на
    # `block`, а не на balancer, потому что ws/grpc — TCP-only (UDP через них не
    # ходит), а падение на TCP — штатное поведение браузеров/приложений (HTTP/3→2).
    _q_domains = [v for v in (hr.get("ProxySites") or []) if v] if quic else []
    if _q_domains:
        rules.append({"type": "field", "network": "udp", "port": "443",
                      "domain": _q_domains, "outboundTag": "block"})
    _add("domain", hr.get("ProxySites"), "balancerTag", "balancer")
    _add("domain", hr.get("DirectSites"), "outboundTag", "direct")
    # ── IP-правила (при IPOnDemand именно здесь происходит резолв) ──────────
    _add("ip", hr.get("BlockIp"), "outboundTag", "block")
    _q_ip = [v for v in (hr.get("ProxyIp") or []) if v] if quic else []
    if _q_ip:
        rules.append({"type": "field", "network": "udp", "port": "443",
                      "ip": _q_ip, "outboundTag": "block"})
    _add("ip", hr.get("ProxyIp"), "balancerTag", "balancer")
    _add("ip", hr.get("DirectIp"), "outboundTag", "direct")

    return rules


# Матчеры, которым нужен geo-файл на клиенте (geoip.dat/geosite.dat/*.dat).
_GEO_PREFIXES = ("geosite:", "geoip:", "ext:")


def _is_geo_token(v) -> bool:
    """Строка-матчер требует geo-файла (geosite:/geoip:/ext:)? Чистая."""
    return isinstance(v, str) and v.strip().lower().startswith(_GEO_PREFIXES)


def strip_geo_from_routing(hr: dict) -> dict:
    """Убрать geo-матчеры (`geosite:`/`geoip:`/`ext:`) из HAPP-routing корзин и
    `DomesticDNSExpectIPs` — для КЛИЕНТОВ БЕЗ geo-файлов (vanilla v2raytun на ПК):
    их xray не находит `geoip.dat`/`geosite.dat` в asset-dir → «Не удаётся найти
    указанный файл» и ядро падает (на мобиле/в INCY/HAPP гео строится в рантайме из
    routing.json, там этого нет). Литеральные домены/IP (без префикса) остаются,
    так что не-гео сплит-роутинг сохраняется. Пустой/не-dict → как есть. Чистая,
    тест=бой."""
    if not isinstance(hr, dict) or not hr:
        return hr
    out = dict(hr)
    for key in ("DirectSites", "ProxySites", "BlockSites",
                "DirectIp", "ProxyIp", "BlockIp", "DomesticDNSExpectIPs"):
        vals = hr.get(key)
        if isinstance(vals, list):
            out[key] = [v for v in vals if not _is_geo_token(v)]
    return out


# UA-маркеры МОБИЛЬНЫХ vanilla-клиентов, где гео-токены БЕЗОПАСНЫ: там Xray без
# sing-box, гео строит само ядро. Подтверждено боем: v2raytun/android (Xray+AWG,
# sing-box'а нет) И v2raytun/ios — оба работают с гео. ДЕСКТОП-сборки (Windows и,
# предположительно, macOS/Linux) несут sing-box ≥1.12, где базы geoip/geosite
# УДАЛЕНЫ → гео-токен роняет TUN («geosite database removed in sing-box 1.12»),
# поэтому desktop гео ВЫРЕЗАЕМ. macOS держим в desktop (поведение не проверено →
# режем = безопасно; подтвердится обратное — добавить сюда). Сигнал — UA
# `v2raytun/<platform>` (`windows|macos|linux|android|ios`; x-device-os v2raytun
# не шлёт). ⚠️ Маркер "ios" НЕ матчит "macos" (в "macos" нет буквы 'i') — важно,
# иначе macОS по ошибке попал бы в «оставить гео»; покрыто тестом.
_GEO_KEEP_UA_MARKERS = ("android", "ios")


def ua_keeps_geo(user_agent: str) -> bool:
    """UA мобильного vanilla-клиента, где гео-токены безопасны (Xray без
    sing-box)? Подтверждены Android и iOS. Чистая, тест=бой."""
    ua = (user_agent or "").lower()
    return any(m in ua for m in _GEO_KEEP_UA_MARKERS)


def should_strip_geo(client_kind: str, user_agent: str, strip_enabled: bool) -> bool:
    """Вырезать ли гео-матчеры (geoip:/geosite:/ext:) из routing-ТЕЛА подписки.

    - форки INCY/HAPP → НЕТ (гео нативно, строят в рантайме из routing-заголовка);
    - strip_enabled=False → НЕТ (kill-switch / прежнее поведение);
    - generic + МОБИЛЬНЫЙ UA (android/ios) → НЕТ (Xray без sing-box → гео работает,
      подтверждено боем);
    - generic + desktop (windows/macos/linux)/unknown → ДА (sing-box ≥1.12 удалил
      гео-базы → иначе TUN не стартует; боевой краш v2raytun на Windows).
    Чистая, тест=бой."""
    if client_kind in ("incy", "happ"):
        return False
    if not strip_enabled:
        return False
    return not ua_keeps_geo(user_agent)


def sanitize_debug_config(raw) -> dict:
    """Нормализует пер-ключ debug-конфиг (из админки → `devices.debug_config`):
    оставляет ТОЛЬКО известные ключи и безопасные типы, остальное отбрасывает.
    Принимает dict ИЛИ JSON-строку (asyncpg отдаёт JSONB по-разному). Ключи:
      • `disable_geo_strip` → bool (debug-ключу НЕ резать гео — полный Xray-конфиг);
      • `container_override` → whitelist скелета (inbounds/log/policy, как container.json);
      • `no_cache` → bool (debug-ключ ОБХОДИТ кэш /sub — живой тест правок; деф. False =
        ведёт себя как обычный ключ, из кэша. Иначе debug «врёт» про поведение прода);
      • `device_limit` → int 0..6 (HWID-лимит слотов для debug-ключа; 0 = безлимит, hwid
        не пишется — прежнее поведение; 1..6 = N-HWID как у обычной подписки).
    Чистая; битьё/не-dict → {} (= эксперимент выключен)."""
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return {}
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    if "disable_geo_strip" in raw:
        out["disable_geo_strip"] = bool(raw.get("disable_geo_strip"))
    co = raw.get("container_override")
    if isinstance(co, str) and co.strip():
        try:
            co = json.loads(co)
        except Exception:
            co = None
    if isinstance(co, dict):
        co = {k: co[k] for k in _CONTAINER_OVERRIDE_KEYS if k in co}
        if co:
            out["container_override"] = co
    if "no_cache" in raw:
        out["no_cache"] = bool(raw.get("no_cache"))
    if "device_limit" in raw:
        try:
            dl = int(raw.get("device_limit") or 0)
        except (TypeError, ValueError):
            dl = 0
        out["device_limit"] = max(0, min(6, dl))   # 0 = безлимит, кламп 1..6
    return out


def debug_no_cache(debug_cfg: dict | None) -> bool:
    """Debug-ключ обходит кэш /sub? Только для debug (`debug_cfg` не None) и только при
    явном `no_cache: true`. Деф. False → debug-ключ ведёт себя как обычный (из кэша).
    Не debug (`None`) → False (обычных клиентов не касается). Чистая, тест=бой."""
    return bool(debug_cfg) and bool(debug_cfg.get("no_cache"))


def debug_device_limit(debug_cfg: dict | None) -> int:
    """HWID-лимит слотов debug-ключа (0 = безлимит, hwid не пишется — прежнее поведение;
    1..6 = N-HWID). Не debug → 0. Чистая, тест=бой."""
    if not debug_cfg:
        return 0
    try:
        return max(0, min(6, int(debug_cfg.get("device_limit") or 0)))
    except (TypeError, ValueError):
        return 0


def debug_keep_geo(debug_cfg: dict | None, global_flag: bool) -> bool:
    """Решение «НЕ резать гео для desktop-vanilla» на debug-ключе. Пер-ключ
    `disable_geo_strip` (из `debug_config`) ВАЖНЕЕ глобального
    `SUB_DEBUG_DISABLE_GEO_STRIP`; не debug-ключ (`debug_cfg is None`) → False
    (обычных клиентов эксперимент не касается). Чистая."""
    if debug_cfg is None:
        return False
    if "disable_geo_strip" in debug_cfg:
        return bool(debug_cfg["disable_geo_strip"])
    return bool(global_flag)


def debug_container_override(debug_cfg: dict | None) -> dict:
    """Пер-ключ оверрайд скелета контейнера (inbounds/log/policy) из debug_config,
    применяется к КАЖДОМУ контейнеру подписки debug-ключа — ПОВЕРХ авто-сборки,
    даже когда глобальный `SUB_CONTAINER_OVERRIDE_ENABLED` выключен. {} если нет.
    Чистая (вход уже прошёл sanitize_debug_config)."""
    if not debug_cfg:
        return {}
    co = debug_cfg.get("container_override")
    return co if isinstance(co, dict) else {}


_ru_direct_cache: dict = {"key": None, "data": None}


def load_ru_direct() -> dict | None:
    """РФ-direct литералы для DESKTOP-vanilla (sing-box без geoip:ru/geosite):
    `core/ru_direct.json` (правится через админку), фолбэк — `.example`. Формат
    `{"DirectSites": [...], "DirectIp": [...]}`. None если нет/битый → инъекции
    нет (desktop остаётся с вырезанным гео, прежнее поведение). Кэш по (path,
    mtime): файл читается не на каждый контейнер, а только при изменении."""
    path = _RU_DIRECT_PATH if _RU_DIRECT_PATH.exists() else _RU_DIRECT_EXAMPLE
    try:
        key = (str(path), path.stat().st_mtime)
    except OSError:
        return None
    if _ru_direct_cache.get("key") == key:
        return _ru_direct_cache.get("data")
    data: dict | None = None
    try:
        with open(path, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            data = loaded
        else:
            log.warning("%s: ожидался объект, получено %s", path.name,
                        type(loaded).__name__)
    except Exception as e:
        log.warning("%s: не смог прочитать — %s (desktop без РФ-литералов)",
                    path.name, e)
    _ru_direct_cache["key"] = key
    _ru_direct_cache["data"] = data
    return data


def merge_ru_direct(hr: dict, ru: dict | None) -> dict:
    """Дописать РФ-литералы `ru` (DirectSites/DirectIp) в `hr` — для desktop-vanilla,
    где geoip:ru/geosite вырезаны (sing-box их не умеет). Дедуп С СОХРАНЕНИЕМ
    порядка (routing.json-правила впереди, РФ-список следом), вход НЕ мутируется.
    Пустой/не-dict `ru` → `hr` как есть. Чистая, тест=бой."""
    if not isinstance(ru, dict) or not ru:
        return hr
    out = dict(hr)
    for key in ("DirectSites", "DirectIp"):
        extra = [x for x in (ru.get(key) or []) if isinstance(x, str) and x.strip()]
        if not extra:
            continue
        base = list(out.get(key) or [])
        seen = set(base)
        merged = base[:]
        for x in extra:
            if x not in seen:
                seen.add(x)
                merged.append(x)
        out[key] = merged
    return out


# ───────────── Оверрайд скелета JSON-контейнера (глобаль + пер-пул) ─────────────
# Владелец правит УНИВЕРСАЛЬНЫЕ (одинаковые для INCY/HAPP/v2raytun) узлы контейнера
# как JSON: sniffing (вкл/destOverride/routeOnly) в `inbounds`, `log`, `policy`.
# Авто-части НЕ редактируются здесь и защищены: outbounds (правятся в Inbounds JSON),
# dns/routing (routing.json/ru_direct.json), observatory.subjectSelector + balancer
# selector/fallbackTag (из тегов нод), remarks/meta (имя сервера). observatory
# interval/timeout + balancer strategy остаются в структурных пер-пул полях / SUB_JSON_*.
# Два уровня (deep-merge): глобальный core/container.json → пер-пул server_pools.
# container_json. Гейт SUB_CONTAINER_OVERRIDE_ENABLED; OFF / нет оверрайда → паритет.
_CONTAINER_OVERRIDE_KEYS = ("inbounds", "log", "policy")
_container_cache: dict = {"key": None, "data": None}


def load_container_override() -> dict:
    """Глобальный оверрайд скелета контейнера из `core/container.json` (Админка →
    Файлы). Нет файла/битый → {} (оверрайда нет → прежнее поведение). Кэш по
    (path, mtime) — читаем не на каждый контейнер. В отличие от ru_direct, фолбэка
    на .example НЕТ: .example — лишь шаблон для редактора, а применяется только
    реально сохранённый файл (пустой оверрайд = паритет). Чистая по сигнатуре."""
    try:
        key = (str(_CONTAINER_PATH), _CONTAINER_PATH.stat().st_mtime)
    except OSError:
        return {}
    if _container_cache.get("key") == key:
        return _container_cache.get("data") or {}
    data: dict = {}
    try:
        with open(_CONTAINER_PATH, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            data = loaded
        else:
            log.warning("container.json: ожидался объект, получено %s", type(loaded).__name__)
    except Exception as e:                              # noqa: BLE001 — fail-soft
        log.warning("container.json: не смог прочитать — %s (без оверрайда скелета)", e)
    _container_cache["key"] = key
    _container_cache["data"] = data
    return data


def _deep_merge(base, patch):
    """Рекурсивный мердж `patch` поверх `base` (вход НЕ мутируется). dict+dict →
    по ключам. list+list: СПИСОК СЛОВАРЕЙ (напр. `inbounds`) → поэлементно по индексу
    (можно пропатчить inbounds[0] не переписывая его целиком); СПИСОК СКАЛЯРОВ (напр.
    `destOverride`/`alpn`) или пустой → patch ЗАМЕНЯЕТ целиком (иначе нельзя УБРАТЬ
    элемент, напр. выкинуть 'quic'). Иначе patch заменяет base. Чистая."""
    if isinstance(base, dict) and isinstance(patch, dict):
        out = {k: copy.deepcopy(v) for k, v in base.items()}
        for k, v in patch.items():
            out[k] = _deep_merge(base[k], v) if k in base else copy.deepcopy(v)
        return out
    if isinstance(base, list) and isinstance(patch, list):
        if (base and patch and all(isinstance(x, dict) for x in base)
                and all(isinstance(x, dict) for x in patch)):
            out = [copy.deepcopy(x) for x in base]
            for i, v in enumerate(patch):
                if i < len(out):
                    out[i] = _deep_merge(out[i], v)
                else:
                    out.append(copy.deepcopy(v))
            return out
        return copy.deepcopy(patch)       # скаляры/пусто/смешанное → замена целиком
    return copy.deepcopy(patch)


def apply_container_override(profile: dict, override: dict | None) -> dict:
    """Deep-merge WHITELIST-ключей (`inbounds`/`log`/`policy`) из `override` в
    `profile`. Авто-части (outbounds/dns/routing/observatory/remarks/meta) не трогаем
    (их ключи из override игнорируем). `inbounds` мерджим ТОЛЬКО если у контейнера он
    уже есть (форки INCY/HAPP) — у vanilla `inbounds: []`, навязывать листенер нельзя
    (второй bind 10808 на десктопе → VPN не стартует). Пусто/не-dict → profile как есть.
    Мутирует и возвращает тот же profile (вызывается в конце билдера). Чистая по whitelist."""
    if not isinstance(override, dict) or not override:
        return profile
    for k in _CONTAINER_OVERRIDE_KEYS:
        v = override.get(k)
        if v is None:
            continue
        if k == "inbounds" and not profile.get("inbounds"):
            continue                                    # vanilla (inbounds=[]) → no-op
        profile[k] = _deep_merge(profile.get(k), v)
    return profile


def _resolve_container_override(overrides: dict | None) -> dict:
    """Эффективный оверрайд скелета для контейнера: глобальный `container.json`
    (все контейнеры) → поверх пер-пул `overrides['container_json']` (JSON-строка/dict;
    пул ЛЮБОГО типа, включая «Обычный» — через build_subscription(server_overrides)).
    Битый пер-пул JSON → игнор (как будто нет). Чистая по сигнатуре (глобаль читается
    из кэш-файла)."""
    glob = load_container_override()
    pp = (overrides or {}).get("container_json")
    pp_dict: dict = {}
    if isinstance(pp, str) and pp.strip():
        try:
            parsed = json.loads(pp)
            pp_dict = parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            pp_dict = {}
    elif isinstance(pp, dict):
        pp_dict = pp
    if not pp_dict:
        return glob
    return _deep_merge(glob, pp_dict) if glob else pp_dict


def _routing_for_client(happ_routing: dict | None, client_kind: str,
                        user_agent: str = "", keep_geo: bool = False) -> dict:
    """happ_routing (routing.json) под клиента. Гео-матчеры вырезаются по
    `should_strip_geo(client_kind, user_agent, SUB_GENERIC_STRIP_GEO)`: desktop-
    vanilla (sing-box ≥1.12 без гео-баз) — режем; МОБИЛЬНЫЙ vanilla (Xray без
    sing-box) и форки INCY/HAPP — оставляем (строят гео сами). `user_agent=""`
    (деф.; легаси-вызовы/тесты) → решение как раньше (generic+флаг → режем).
    ДЛЯ DESKTOP взамен вырезанного geoip:ru дописываем РФ-литералы из
    `ru_direct.json` (гейт `SUB_DESKTOP_RU_DIRECT`) — так desktop-vanilla получает
    РФ-директ без гео-баз, а мобильным/форкам этот список НЕ едет (у них geoip:ru).
    Вызывается КАЖДЫМ контейнер-билдером, чтобы правило срабатывало на ВСЕХ путях
    (обычные контейнеры, пулы подключений в web.py, СВОБОДА/обход). Чистая.

    keep_geo — ДЕБАГ-эксперимент (вычислен в web.py по `debug_keep_geo`): на
    debug-ключе гео НЕ режем даже для desktop (отдаём полный Xray-конфиг с
    geoip/geosite, чтобы проверить ядро Xray на v2raytun). Обычных клиентов (deф.
    False) не касается."""
    hr = happ_routing or {}
    strip = should_strip_geo(client_kind, user_agent, config.SUB_GENERIC_STRIP_GEO)
    if keep_geo:
        strip = False   # debug-ключ: отдаём гео целиком (эксперимент)
    if hr and strip:
        hr = strip_geo_from_routing(hr)
        if getattr(config, "SUB_DESKTOP_RU_DIRECT", True):
            hr = merge_ru_direct(hr, load_ru_direct())
    return hr


def finalmask_from_qs(qs: dict) -> dict | None:
    """`fm=<json>` панельной ссылки → `streamSettings.finalmask` ВЕРБАТИМ. ЧИСТАЯ (тест=бой).

    3x-ui упаковывает `streamSettings.finalmask` инбаунда (TCP mask: фрагментация
    tlshello, UDP salamander у hysteria и т.п.) в query-параметр `fm` ссылки. Раньше
    мы читали его ТОЛЬКО ради hysteria-salamander, поэтому включённая на ноде маска
    в JSON-подписку не попадала вовсе (дек-2026: владелец включил TCP mask на WS TLS —
    в outbound её не было). Теперь отдаём как есть: что настроено на ноде, то и едет
    клиенту, без разбора по полям и без хардкода.

    Нет `fm` / не JSON / не объект / пустой → None (вывод байт-в-байт прежний).
    """
    raw = _q1(qs, "fm")
    if not raw:
        return None
    try:
        data = json.loads(urllib.parse.unquote(raw))
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) and data else None


def _hysteria_salamander(qs: dict) -> str | None:
    """Пароль salamander-обфускации из hysteria2-URI: плоский obfs-password,
    иначе из fm=<json> (REG-056: udp[].salamander)."""
    pw = _q1(qs, "obfs-password")
    if pw:
        return pw
    fm = _q1(qs, "fm")
    if fm:
        try:
            data = json.loads(urllib.parse.unquote(fm))
            for u in (data.get("udp") or []):
                if u.get("type") == "salamander":
                    s = u.get("settings") or {}
                    if s.get("password"):
                        return s["password"]
        except Exception:
            pass
    return None


def uri_to_outbound(uri: str, tag: str) -> dict | None:
    """Подписочный URI (vless/hysteria2/trojan) → Xray outbound. None если не
    распарсили (fail-soft: такой outbound просто не попадёт в контейнер)."""
    try:
        uri = (uri or "").strip()
        if not uri or "://" not in uri:
            return None
        scheme = uri.split("://", 1)[0].lower()
        p = urllib.parse.urlparse(uri)
        host = p.hostname or ""
        port = p.port or 443
        qs = urllib.parse.parse_qs(p.query)
        if not host:
            return None

        if scheme == "vless":
            uuid = urllib.parse.unquote(p.username or "")
            if not uuid:
                return None
            user = {"id": uuid, "encryption": "none"}
            flow = _q1(qs, "flow")
            if flow:
                user["flow"] = flow
            return {
                "tag": tag, "protocol": "vless",
                "settings": {"vnext": [{"address": host, "port": port, "users": [user]}]},
                "streamSettings": _stream_settings(qs, host),
            }

        # Hysteria2 URI → outbound `protocol:"hysteria"` (форк xray поддерживает
        # именно так; `hysteria2` как транспорт ядро не знает).
        if scheme in ("hysteria2", "hy2", "hysteria"):
            pwd = urllib.parse.unquote(p.username or "")
            # fp — ТОЛЬКО если нода его прислала (hysteria uTLS-fp обычно не несёт; дефолт
            # «chrome» больше НЕ навязываем — нет fp на ноде → нет fp у клиента).
            tls = {"serverName": _q1(qs, "sni") or host}
            fp = _q1(qs, "fp")
            if fp:
                tls["fingerprint"] = fp
            alpn = _q1(qs, "alpn")
            if alpn:
                tls["alpn"] = alpn.split(",")
            if _q1(qs, "insecure") in ("1", "true"):
                tls["allowInsecure"] = True
            # udpIdleTimeout — простой UDP-сессии до закрытия (xray-доки: 2–600с).
            # Настраиваемый (SUB_HYSTERIA_UDP_IDLE_TIMEOUT), клампим в допустимый диапазон;
            # раньше хардкод 60 (минимум) рвал игровые/голосовые UDP-сессии по простою.
            _uit = config.SUB_HYSTERIA_UDP_IDLE_TIMEOUT
            _uit = max(2, min(600, _uit)) if isinstance(_uit, int) and _uit > 0 else 120
            ss = {
                "network": "hysteria", "security": "tls", "tlsSettings": tls,
                "hysteriaSettings": {"auth": pwd, "version": 2, "udpIdleTimeout": _uit},
            }
            # Маска ноды: `fm` целиком (там может быть не только udp-salamander, но и
            # tcp-фрагментация), иначе — собранный из плоского obfs-password salamander.
            _fm = finalmask_from_qs(qs) if config.SUB_JSON_FINALMASK_FROM_LINK else None
            if _fm:
                ss["finalmask"] = _fm
            else:
                sal = _hysteria_salamander(qs)
                if sal:
                    ss["finalmask"] = {"udp": [{"type": "salamander",
                                                "settings": {"password": sal}}]}
            # Клиентская правка инбаунда (`_sihastream`): применяем ВЕРБАТИМ, идентичность
            # ноды (auth/salamander/serverName) сохраняем (merge_client_stream_override).
            # Раньше hysteria эту ветку не проходила → правка инбаунда игнорилась (баг).
            _ov = _decode_sihastream(qs)
            if _ov:
                ss = merge_client_stream_override(ss, _ov)
            return {
                "tag": tag, "protocol": "hysteria",
                "settings": {"address": host, "port": port, "version": 2},
                "streamSettings": ss,
            }

        if scheme == "trojan":
            pwd = urllib.parse.unquote(p.username or "")
            return {
                "tag": tag, "protocol": "trojan",
                "settings": {"servers": [{"address": host, "port": port, "password": pwd}]},
                "streamSettings": _stream_settings(qs, host),
            }

        return None
    except Exception as e:
        log.debug("uri_to_outbound: не распарсил %.60s: %s", uri, e)
        return None


# xHTTP packet-up keepalive для JSON-подписки — значения 1:1 из рабочего
# per-connection конфига ноды (packet-up за nginx). `extra.xmux.hKeepAlivePeriod`
# держит соединение «тёплым» на простое (иначе idle-обрыв → HAPP переподключался).
# Держать синхронно с инбаундом ноды (packet-up) и per-connection ссылкой.
# Скелет-константа (как _BAL_STRATEGY/_POLICY) — правь здесь, не инлайнь по месту.
_XHTTP_PACKET_UP_KEEPALIVE = {
    "mode": "packet-up",
    "scMaxConcurrentPosts": 10,
    "scMaxEachPostBytes": 1000000,
    "scMinPostsIntervalMs": 30,
    "extra": {
        "mode": "packet-up",
        "xPaddingBytes": "100-1000",
        "xmux": {
            "cMaxReuseTimes": 0,
            "hKeepAlivePeriod": 30,
            "hMaxRequestTimes": "600-900",
            "hMaxReusableSecs": "1800-3000",
            "maxConcurrency": "",
            "maxConnections": "4",
        },
    },
}


# Клиентская конфигурация подключения (инбаунда): владелец в админке ВИДИТ и
# правит ПОЛНЫЙ streamSettings этого инбаунда (карточка «Конфигурация
# подключения»). Правка едет в URI приватным параметром `_sihastream`
# (b64 JSON = полный streamSettings-оверрайд), который кладёт xray_api при сборке
# JSON-контейнеров (за SUB_INBOUND_CLIENT_STREAM_ENABLED). Здесь мы его декодим и
# применяем ВЕРБАТИМ (merge_client_stream_override), подставляя лишь идентичность
# ноды. В сам конфиг `_sihastream` НЕ попадает. Нет/битьё → {} → прежняя выдача.
_SIHASTREAM_PARAM = "_sihastream"


def _decode_sihastream(qs: dict) -> dict:
    """`_sihastream` из URI (b64 JSON) → полный streamSettings-оверрайд инбаунда.
    Битьё/нет → {}. Чистая."""
    raw = _q1(qs, _SIHASTREAM_PARAM)
    if not raw:
        return {}
    try:
        import base64 as _b64
        data = _b64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8")
        obj = json.loads(data)
        return obj if isinstance(obj, dict) else {}
    except Exception:                                   # noqa: BLE001 — fail-soft
        return {}


def merge_client_stream_override(base_ss: dict, override_ss: dict) -> dict:
    """Применить ПОЛНЫЙ клиентский streamSettings-оверрайд инбаунда (`override_ss`,
    то, что владелец правит в карточке инбаунда) поверх вычисленного из ноды
    `base_ss`.

    Оверрайд берётся ВЕРБАТИМ — владелец задаёт клиентские поля как есть
    (fingerprint/alpn/xhttp-keepalive/mux/multiMode/sockopt и т.п.), — НО
    ИДЕНТИЧНОСТЬ подключения всегда берётся из `base_ss`: транспорт (`network`),
    безопасность (`security`) и привязанные к ноде/домену поля (host/serverName/
    path/serviceName + reality-ключи). Иначе правка клиентских полей заморозила бы
    host/путь (рукопожатие рвётся при смене домена инбаунда) или сменила бы
    транспорт в обход ноды. Пустой/битый оверрайд → копия base. Чистая, тест=бой."""
    if not isinstance(override_ss, dict) or not override_ss:
        return copy.deepcopy(base_ss if isinstance(base_ss, dict) else {})
    base = base_ss if isinstance(base_ss, dict) else {}
    res = copy.deepcopy(override_ss)
    network = base.get("network") or res.get("network") or "tcp"
    security = base.get("security") or res.get("security") or "none"
    res["network"] = network
    res["security"] = security

    # Безопасность: serverName / reality-ключи — ВСЕГДА из ноды.
    if security == "tls":
        b = base.get("tlsSettings") or {}
        t = res.get("tlsSettings")
        if not isinstance(t, dict):
            t = {}
            res["tlsSettings"] = t
        # serverName — ИДЕНТИЧНОСТЬ ноды: ВСЕГДА из базы (ни ручная правка, ни превью НЕ
        # переопределяют SNI — иначе заморозит домен и порвёт рукопожатие при его смене).
        if b.get("serverName") is not None:
            t["serverName"] = b["serverName"]
        # fingerprint / alpn — КЛИЕНТСКИЕ: правка владельца важнее; пусто у него → из базы.
        for k in ("fingerprint", "alpn"):
            if not t.get(k) and b.get(k) is not None:
                t[k] = b[k]
    elif security == "reality":
        b = base.get("realitySettings") or {}
        t = res.get("realitySettings")
        if not isinstance(t, dict):
            t = {}
            res["realitySettings"] = t
        for k in ("serverName", "publicKey", "shortId"):
            if b.get(k) is not None:
                t[k] = b[k]
    else:                                   # security=none → чистим settings безопасности
        res.pop("tlsSettings", None)
        res.pop("realitySettings", None)

    # finalmask — настройка НОДЫ (маска/обфускация): правка владельца важнее, но если
    # он её не задал, маска ноды НЕ теряется (как fingerprint/alpn выше).
    if res.get("finalmask") in (None, {}, []) and base.get("finalmask"):
        res["finalmask"] = copy.deepcopy(base["finalmask"])

    # Транспорт: host / path / serviceName — ВСЕГДА из ноды.
    if network == "ws":
        b = base.get("wsSettings") or {}
        t = res.get("wsSettings")
        if not isinstance(t, dict):
            t = {}
            res["wsSettings"] = t
        if "path" in b:
            t["path"] = b["path"]
        bh = (b.get("headers") or {}).get("Host")
        if bh:
            h = t.get("headers")
            if not isinstance(h, dict):
                h = {}
                t["headers"] = h
            h["Host"] = bh
    elif network == "grpc":
        b = base.get("grpcSettings") or {}
        t = res.get("grpcSettings")
        if not isinstance(t, dict):
            t = {}
            res["grpcSettings"] = t
        if "serviceName" in b:
            t["serviceName"] = b["serviceName"]
    elif network == "xhttp":
        b = base.get("xhttpSettings") or {}
        t = res.get("xhttpSettings")
        if not isinstance(t, dict):
            t = {}
            res["xhttpSettings"] = t
        if "path" in b:
            t["path"] = b["path"]
        if b.get("host"):
            t["host"] = b["host"]
    elif network == "hysteria":
        # Идентичность ноды: auth (пароль) + version в hysteriaSettings и salamander-обфускация
        # (finalmask) — клиент ОБЯЗАН совпадать с нодой, иначе рукопожатие рвётся. serverName
        # форсится в блоке security==tls выше. Клиентское (udpIdleTimeout/fingerprint/
        # allowInsecure и т.п.) — из правки владельца. ⚠️ auth в превью = плейсхолдер-UUID,
        # поэтому форс из ноды КРИТИЧЕН (иначе уйдёт фейковый пароль).
        b = base.get("hysteriaSettings") or {}
        t = res.get("hysteriaSettings")
        if not isinstance(t, dict):
            t = {}
            res["hysteriaSettings"] = t
        for k in ("auth", "version"):
            if b.get(k) is not None:
                t[k] = b[k]
        if base.get("finalmask") is not None:
            res["finalmask"] = copy.deepcopy(base["finalmask"])
        else:
            res.pop("finalmask", None)
    return res


def client_stream_url_patch(network: str, security: str, override_ss: dict) -> dict[str, str]:
    """Клиентская правка инбаунда (`override_ss` = полный streamSettings в OUTBOUND-форме,
    как её правит владелец в админке) → патч query-параметров vless-ССЫЛКИ (PLAIN-подписка).

    В JSON-подписке правка применяется через приватный `_sihastream`; обычный vless-клиент
    его игнорирует, поэтому для PLAIN клиентские поля правки кладём ПРЯМО в query панельной
    ссылки. Отдаём ТОЛЬКО то, что владелец реально меняет (клиентские поля); ИДЕНТИЧНОСТЬ
    ноды (host/path/sni/serviceName/транспорт/reality-ключи) НЕ трогаем — она остаётся из
    панельной ссылки (ровно как merge_client_stream_override форсит её в JSON). Итог: PLAIN
    отдаёт тот же клиентский конфиг, что и JSON (у которого та же правка) → безопасно.

    network/security — из ПАНЕЛЬНОЙ ссылки (что реально у клиента; у xhttp за nginx нода
    может быть security=none, а клиент — tls). Маппинг (как панель кодирует ссылку):
      • tls:     tlsSettings.fingerprint → fp;  alpn(list) → alpn(csv)
      • reality: realitySettings.fingerprint → fp;  spiderX → spx
      • xhttp:   xhttpSettings.mode → mode;  xhttpSettings.extra(dict) → `extra`(JSON ВЕРБАТИМ)
                 — клиент для xhttp читает packet-up из `extra` (как build_exit_plain_links;
                 типы значений сохраняются as-is: "65536"/`0`/`""` значащие, не нормализуем).
    Правка без поля для ЭТОГО транспорта (напр. нет xhttpSettings.extra) → его НЕ эмитим
    (панельное значение сохраняется). Пусто/не наш формат → {}. Чистая, тест=бой."""
    if not isinstance(override_ss, dict) or not override_ss:
        return {}
    net = (network or "").lower()
    sec = (security or "").lower()
    patch: dict[str, str] = {}
    if sec == "tls":
        tls = override_ss.get("tlsSettings") or {}
        if tls.get("fingerprint"):
            patch["fp"] = str(tls["fingerprint"])
        alpn = tls.get("alpn")
        if isinstance(alpn, list) and alpn:
            patch["alpn"] = ",".join(str(a) for a in alpn)
    elif sec == "none":
        # ДОБАВЛЕНО: Извлечение TLS-параметров из externalProxy для xHTTP за Nginx
        ext_proxy_list = override_ss.get("externalProxy")
        if isinstance(ext_proxy_list, list) and len(ext_proxy_list) > 0:
            ext_proxy = ext_proxy_list[0]
            # Извлекаем fingerprint, если он задан в externalProxy
            if ext_proxy.get("fingerprint"):
                patch["fp"] = str(ext_proxy["fingerprint"])
            # Извлекаем alpn, если он задан в externalProxy
            alpn = ext_proxy.get("alpn")
            if isinstance(alpn, list) and alpn:
                patch["alpn"] = ",".join(str(a) for a in alpn)
    elif sec == "reality":
        rs = override_ss.get("realitySettings") or {}
        if rs.get("fingerprint"):
            patch["fp"] = str(rs["fingerprint"])
        if rs.get("spiderX"):
            patch["spx"] = str(rs["spiderX"])
    if net == "xhttp":
        xs = override_ss.get("xhttpSettings") or {}
        if xs.get("mode"):
            patch["mode"] = str(xs["mode"])
        extra = xs.get("extra")
        if isinstance(extra, dict) and extra:
            patch["extra"] = json.dumps(extra, separators=(",", ":"), ensure_ascii=False)
    return patch


def _stream_settings(qs: dict, host: str) -> dict:
    """streamSettings по query-параметрам URI (network + security + транспорт).

    Клиентская правка инбаунда: если в URI есть `_sihastream` (полный streamSettings-
    оверрайд, за SUB_INBOUND_CLIENT_STREAM_ENABLED), он применяется ВЕРБАТИМ поверх
    вычисленного из ноды (идентичность — транспорт/host/path/sni — сохраняется, см.
    merge_client_stream_override). Нет `_sihastream` → прежнее поведение."""
    network = _q1(qs, "type", "tcp") or "tcp"
    security = _q1(qs, "security", "none") or "none"
    ss: dict = {"network": network}

    if security == "reality":
        ss["security"] = "reality"
        rs = {
            "serverName": _q1(qs, "sni"),
            "publicKey": _q1(qs, "pbk"),
            "shortId": _q1(qs, "sid"),
            "show": False,
        }
        fp = _q1(qs, "fp")              # fingerprint — ТОЛЬКО если нода прислала (без дефолта)
        if fp:
            rs["fingerprint"] = fp
        spx = _q1(qs, "spx")            # spiderX — если нода задаёт (иначе дефолт)
        if spx:
            rs["spiderX"] = spx
        ss["realitySettings"] = rs
    elif security == "tls":
        tls = {"serverName": _q1(qs, "sni") or host}
        fp = _q1(qs, "fp")
        if fp:
            tls["fingerprint"] = fp
        alpn = _q1(qs, "alpn")
        if alpn:
            tls["alpn"] = alpn.split(",")
        ss["security"] = "tls"
        ss["tlsSettings"] = tls
    else:
        ss["security"] = "none"

    if network == "ws":
        ws = {"path": _q1(qs, "path", "/") or "/"}
        hhdr = _q1(qs, "host")
        if hhdr:
            ws["headers"] = {"Host": hhdr}
        ss["wsSettings"] = ws
    elif network == "grpc":
        ss["grpcSettings"] = {"serviceName": _q1(qs, "serviceName") or ""}
        # gRPC работает ТОЛЬКО поверх HTTP/2 → TLS обязан согласовать ALPN h2.
        # Симптом бага: на INCY работает лишь сервер без grpc (США с xhttp), а
        # Латвия/Нидерланды с grpc мертвы (ws идентичен). На HAPP при переключении
        # на grpc — обрыв и утечка реального IP. Две причины, обе тут:
        #   1) alpn не задан → нет h2 (проставляем, если нода не прислала свой);
        #   2) fingerprint=`randomized` РАНДОМИЗИРУЕТ ALPN (uTLS) и стирает h2 →
        #      grpc не встаёт. Демоутим на `randomizednoalpn`: та же маскировка
        #      ClientHello, но ALPN берётся НАШ (h2). См. incy-docs/share-links.
        if ss.get("security") == "tls":
            tls = ss["tlsSettings"]
            tls.setdefault("alpn", ["h2"])
            if tls.get("fingerprint") == "randomized":
                tls["fingerprint"] = "randomizednoalpn"
    elif network == "xhttp":
        xs = {"path": _q1(qs, "path", "/") or "/", "host": _q1(qs, "host") or host}
        # keepalive-блок xhttp за `SUB_JSON_XHTTP_KEEPALIVE` — packet-up + xmux-
        # keepalive + sc* 1:1 с нодой. Раньше JSON-outbound xhttp шёл голым
        # {path,host} → mode=auto без keepalive → idle-обрыв, HAPP переподключался
        # (INCY выживал сам). Владелец может переопределить весь блок правкой
        # инбаунда (`_sihastream` ниже).
        if config.SUB_JSON_XHTTP_KEEPALIVE:
            xs.update(copy.deepcopy(_XHTTP_PACKET_UP_KEEPALIVE))
        # SUB_JSON_XHTTP_FROM_LINK: `extra`/`mode` берём из ПАНЕЛЬНОЙ ссылки — это
        # реальный xhttpSettings НОДЫ (как его упаковал 3x-ui в ссылку), не скелет.
        # Накрывает скелет-`extra` выше → JSON получает те же packet-up-поля
        # (xmux/scMaxEachPostBytes/uplinkHTTPMethod), что уже отдаёт plain. Нет `extra`
        # в ссылке (не-packet-up xhttp) → остаётся скелет (фолбэк). ВЕРБАТИМ, типы as-is.
        if config.SUB_JSON_XHTTP_FROM_LINK:
            _ex = _q1(qs, "extra")
            if _ex:
                try:
                    _exj = json.loads(_ex)
                    if isinstance(_exj, dict) and _exj:
                        xs["extra"] = _exj
                except (ValueError, TypeError):
                    pass
            _md = _q1(qs, "mode")
            if _md:
                xs["mode"] = _md
        ss["xhttpSettings"] = xs

        # ИСПРАВЛЕНИЕ: Форсируем добавление tlsSettings для xHTTP, если в ссылке
        # передан fingerprint или alpn, даже если security="none" (например, при
        # использовании externalProxy).
        fp = _q1(qs, "fp")
        alpn = _q1(qs, "alpn")

        # Если есть fp или alpn, или если security явно tls, создаем tlsSettings
        if fp or alpn or security == "tls":
            tls = {"serverName": _q1(qs, "sni") or host}
            if fp:                       # fingerprint — ТОЛЬКО если нода прислала (без дефолта
                tls["fingerprint"] = fp  # «chrome»: нет fp на ноде → нет fp у клиента)
            if alpn:
                tls["alpn"] = alpn.split(",")

            # Важно: меняем security на "tls" для клиента, так как он должен
            # подключаться по TLS, даже если нода (unix-сокет) слушает без него.
            ss["security"] = "tls"
            ss["tlsSettings"] = tls

    # finalmask (TCP mask / обфускация) — НАСТРОЙКА НОДЫ: отдаём клиенту как есть.
    # Гейт `SUB_JSON_FINALMASK_FROM_LINK` — kill-switch, если клиент подавится полем.
    if config.SUB_JSON_FINALMASK_FROM_LINK:
        _fm = finalmask_from_qs(qs)
        if _fm:
            ss["finalmask"] = _fm

    # Клиентская правка инбаунда (`_sihastream` = полный streamSettings): применяем
    # ВЕРБАТИМ поверх вычисленного, идентичность ноды сохраняем. Нет правки → base.
    _ov = _decode_sihastream(qs)
    if _ov:
        return merge_client_stream_override(ss, _ov)
    return ss


def _decoy_reality(tag: str) -> dict:
    """Косметический VLESS-TCP-REALITY outbound (см. блок _DECOY_* выше).
    Ставится первым: клиент берёт из первого proxy-outbound'а имя контейнера и
    бейдж транспорта. В observatory/балансировщик НЕ входит.

    Адрес — 127.0.0.1 (не реальный сервер и не внешний домен): клиенты, что
    пингуют каждый outbound (HAPP/v2raytun), получают мгновенный refused и
    показывают decoy как нерабочий (n/a), без коннекта наружу. Реальный трафик
    не страдает — он идёт через balancer из реальных тегов (у него fallbackTag).
    serverName оставляем доменным — он только в бейдж/SNI, наружу не ходит."""
    return {
        "tag": tag, "protocol": "vless",
        "settings": {"vnext": [{
            "address": _DECOY_ADDR, "port": 443,
            "users": [{"id": _DECOY_UUID, "encryption": "none",
                       "flow": "xtls-rprx-vision"}],
        }]},
        "streamSettings": {
            "network": "tcp", "security": "reality",
            "realitySettings": {
                "serverName": _DECOY_SNI, "fingerprint": "chrome",
                "publicKey": _DECOY_PBK, "shortId": "", "show": False,
            },
        },
    }


def _build_decoy(tag: str, configured=None) -> dict:
    """Decoy-outbound с тегом tag. Если задан config.SUB_JSON_DECOY_URI —
    строим из этого реального URI (реальный reality-endpoint: нода узнаёт свой
    pbk/sid → нет «received real certificate»; с рабочим uid ещё и пингуется).
    Иначе — синтетический decoy (reality на 127.0.0.1, показывается нерабочим).
    В обоих случаях decoy вне observatory/балансировщика (см. build_profile)."""
    uri = (configured or "").strip()
    if uri:
        ob = uri_to_outbound(uri, tag=tag)
        if ob:
            return ob
        log.warning("SUB_JSON_DECOY_URI не распарсился, беру синтетический decoy")
    return _decoy_reality(tag)


def build_profile(shown_name: str, uris: list[str], client_kind: str,
                  happ_routing: dict | None = None,
                  cdn_reserve: dict | None = None,
                  overrides: dict | None = None,
                  user_agent: str = "", keep_geo: bool = False, *, prepared: list[dict] | None = None, decoy_uri=None) -> dict | None:
    """Один контейнер (элемент массива подписки) для одного сервера.
    Возвращает None если не удалось собрать ни одного outbound'а.

    cdn_reserve (Phase 5, АВТО-резерв) — синтетический CDN-outbound (см.
    build_cdn_outbound). Если задан: становится `fallbackTag` балансировщика
    (используется, только когда ВСЕ основные мертвы по observatory) и НЕ входит
    в subjectSelector/selector — т.е. не пингуется и не берёт трафик, пока жив
    хоть один основной. Интервал observatory при этом ускоряется до
    config.SUB_CDN_OBSERVATORY_INTERVAL. None → поведение как раньше (fallbackTag
    = первый реальный тег), полный паритет.

    Имя контейнера: INCY — из тега первого proxy-outbound'а; HAPP/generic — из
    `remarks`. Без decoy первый реальный outbound получает tag = display_name,
    остальные — ASCII-теги без пересечения по префиксу (иначе observatory INCY
    пингует только первый). С decoy (config.SUB_JSON_DECOY_REALITY) имя/бейдж
    даёт фейковый reality-outbound первым, а все реальные получают ASCII-теги;
    observatory/балансировщик работают ТОЛЬКО по реальным тегам.

    decoy (config.SUB_JSON_DECOY_REALITY) даёт бейдж «VLESS TCP REALITY» и
    добавляется ТОЛЬКО форк-клиентам (INCY/HAPP): они меряют пинг через
    burstObservatory, откуда decoy исключён, поэтому он им не мешает. Vanilla
    xray (generic/v2raytun) пингует КАЖДЫЙ outbound и берёт пинг профиля с
    первого — там decoy (нерабочий) уронил бы весь контейнер в n/a, а бейджа
    он всё равно не даёт (форк-фича). Поэтому generic отдаём без decoy —
    только реальные подключения, у которых пинг показывается.
    """
    proxies: list[dict] = list(prepared or [])
    for uri in uris:
        ob = uri_to_outbound(uri, tag="")   # тег назначим ниже
        if ob:
            proxies.append(ob)
    if not proxies:
        return None

    # Один outbound (один транспорт сервера, без АВТО-резерва) → observatory/balancer
    # НЕ нужны: пинговать/выбирать нечего, а постоянный ping-зонд зря грузит клиента
    # (особенно HAPP). Роутим tcp,udp напрямую на единственный outbound. Мультитранспорт
    # или АВТО-резерв (cdn_reserve) observatory СОХРАНЯЮТ — там он выбирает лучший /
    # детектит failover на резерв.
    single_outbound = len(proxies) == 1 and cdn_reserve is None

    # decoy — только форк-клиенты (INCY/HAPP) с observatory; vanilla (generic/
    # v2raytun) пингует каждый outbound → decoy уронил бы контейнер в n/a. При
    # одиночном outbound observatory нет → decoy (бейдж через observatory) бессмыслен.
    use_decoy = (bool(config.SUB_JSON_DECOY_REALITY)
                 and client_kind in ("incy", "happ") and not single_outbound)

    for idx, ob in enumerate(proxies):
        proto = ob.get("protocol", "proxy")
        # С decoy имя контейнера даёт decoy → все реальные носят ASCII-теги.
        ob["tag"] = f"{proto}-{idx}" if (use_decoy or idx) else shown_name
        if client_kind == "incy":
            ob["meta"] = {"serverDescription": _project.title("server_description")}

    # subjectSelector/selector — только реальные теги: decoy не пингуется и не
    # маршрутизируется (весь tcp,udp уходит на balancer из этих тегов).
    real_tags = [o["tag"] for o in proxies]

    outbounds: list[dict] = list(proxies)
    if use_decoy:
        decoy = _build_decoy(shown_name,decoy_uri)
        if client_kind == "incy":       # meta.serverDescription — только INCY
            decoy["meta"] = {"serverDescription": _project.title("server_description")}
        outbounds.insert(0, decoy)      # первым — источник имени/бейджа клиента

    # ── routing/dns/fakedns из core/routing.json (fail-soft) ──
    # Если happ_routing не передан или пуст — берём встроенные дефолты (тот же
    # вывод, что и раньше): AsIs, единственное правило tcp,udp→balancer, DNS
    # = 8.8.8.8, без fakedns. Так тесты и клиенты без routing.json не ломаются.
    hr = _routing_for_client(happ_routing, client_kind, user_agent, keep_geo)
    domain_strategy = (hr.get("DomainStrategy") or "").strip() or "AsIs"
    extra_rules = _happ_to_xray_rules(hr)
    dns_cfg = _happ_to_xray_dns(hr) or copy.deepcopy(_DNS)
    use_fakedns = _is_true(hr.get("FakeDNS"))

    inbounds = inbounds_for(client_kind)
    routing_rules: list[dict] = list(extra_rules)
    service_outbounds: list[dict] = [
        {"tag": "direct", "protocol": "freedom"},
        {"tag": "block", "protocol": "blackhole"},
    ]

    if use_fakedns:
        # sniffing.destOverride: fakedns ПЕРВЫМ — иначе http/tls sniffer вернёт
        # реальный домен без консультации с fakedns, и весь смысл теряется.
        for inb in inbounds:
            sniff = inb.setdefault("sniffing", {"enabled": True, "destOverride": []})
            sniff["enabled"] = True
            do = list(sniff.get("destOverride") or [])
            if "fakedns" in do:
                do.remove("fakedns")
            do.insert(0, "fakedns")
            sniff["destOverride"] = do
        # DNS-servers: fakedns первым (чтобы клиент получал сначала фейковый IP,
        # а сниффинг потом резолвил его обратно в домен для правил).
        dns_srv = list(dns_cfg.get("servers") or [])
        if not any((s == "fakedns") or (isinstance(s, dict) and s.get("address") == "fakedns")
                   for s in dns_srv):
            dns_srv.insert(0, "fakedns")
        dns_cfg = {**dns_cfg, "servers": dns_srv}
        # dns outbound + перехват реальных DNS-запросов клиента (порт 53)
        # ПЕРЕД остальными правилами: без него приложения, что шлют DNS напрямую
        # мимо системного резолвера (например, DoH-запросы к 8.8.8.8:53), уйдут
        # через balancer и никогда не пройдут через fakedns.
        service_outbounds.append({"tag": "dns-out", "protocol": "dns"})
        routing_rules.insert(0, {"type": "field", "port": 53, "outboundTag": "dns-out"})

    # Phase 5: АВТО-резерв. cdn_reserve вне observatory/selector — только как
    # fallbackTag; при его наличии ускоряем пинг основных для быстрого failover.
    ping_cfg = dict(_OBS_PING)
    # Интервал по типу клиента: HAPP — свой (короткий) для быстрого failover.
    # overrides (пулы v2) → пер-пул интервал/стратегия/policy; None → глобал.
    ping_cfg["interval"] = _observatory_interval(client_kind, overrides)
    fallback_tag = real_tags[0]
    reserve_outbounds: list[dict] = []
    if cdn_reserve is not None:
        # АВТО-резерв (БС) форсит свой ускоренный интервал поверх клиентского.
        ping_cfg["interval"] = config.SUB_CDN_OBSERVATORY_INTERVAL
        fallback_tag = cdn_reserve["tag"]
        reserve_outbounds = [cdn_reserve]

    if single_outbound:
        # Один outbound → без observatory/balancer: финальное правило роутит
        # tcp,udp напрямую на него (пользовательские правила routing.json — перед ним).

        # ИСПРАВЛЕНИЕ: Переписываем правила, заменяя balancerTag на прямой outboundTag
        fixed_rules = []
        for r in routing_rules:
            if r.get("balancerTag") == "balancer":
                # Убираем balancerTag и ставим outboundTag на единственное подключение
                r = {k: v for k, v in r.items() if k != "balancerTag"}
                r["outboundTag"] = real_tags[0]
            fixed_rules.append(r)

        profile: dict = {
            "inbounds": inbounds,
            "routing": {
                "domainStrategy": domain_strategy,
                "rules": fixed_rules + [
                    {"type": "field", "network": "tcp,udp", "outboundTag": real_tags[0]},
                ],
            },
            "outbounds": outbounds + service_outbounds,
            "dns": dns_cfg,
            "policy": _policy(overrides),
        }
    else:
        # Балансировщик + observatory ходят парой (см. _balancer_setup): leastLoad↔
        # burstObservatory (дефолт), leastPing↔классический observatory. Единый выбор
        # на всю подписку, для всех клиентов (INCY/HAPP/v2raytun).
        _obs_key, _obs_val, _strategy = _balancer_setup(list(real_tags),
                                                        ping_cfg["interval"], overrides)
        profile = {
            "inbounds": inbounds,
            _obs_key: _obs_val,
            "routing": {
                "domainStrategy": domain_strategy,
                # fallbackTag — трафик идёт сразу через реальный outbound, пока
                # observatory не набрал пинги (иначе на холодном старте балансер
                # без выбора роняет соединение — v2raytun «вообще не работает»).
                # С Phase 5 cdn_reserve fallbackTag = CDN-резерв: срабатывает только
                # когда весь selector мёртв (все основные без пинга при БС).
                "balancers": [{"tag": "balancer", "selector": list(real_tags),
                               "fallbackTag": fallback_tag,
                               "strategy": _strategy}],
                # Пользовательские правила (Block/Direct/Proxy) идут ПЕРЕД финалом:
                # финал ловит всё оставшееся в balancer, поэтому если его поставить
                # первым — специфичные правила никогда не сработают.
                "rules": routing_rules + [
                    {"type": "field", "network": "tcp,udp", "balancerTag": "balancer"},
                ],
            },
            "outbounds": outbounds + reserve_outbounds + service_outbounds,
            "dns": dns_cfg,
            "policy": _policy(overrides),
        }
    if use_fakedns:
        profile["fakedns"] = copy.deepcopy(_FAKEDNS_POOL)
    _apply_log_level(profile)   # для ВСЕХ клиентов (дефолт none — логи не копятся)
    _apply_stats(profile)       # stats-движок только при SUB_JSON_CLIENT_STATS (дефолт off)
    if client_kind == "happ":
        profile["remarks"] = shown_name
        profile["meta"] = {"serverDescription": _project.title("server_description")}
    elif client_kind != "incy":
        profile["remarks"] = shown_name    # generic (v2raytun/vanilla xray)
    # Оверрайд скелета (sniffing/log/policy): серверные контейнеры — только ГЛОБАЛЬНЫЙ
    # (build_subscription зовёт без overrides); авто-части защищены (whitelist).
    if config.SUB_CONTAINER_OVERRIDE_ENABLED:
        apply_container_override(profile, _resolve_container_override(overrides))
    return profile


def server_shown_name(server: dict) -> str:
    """Имя контейнера: display_name → name → #id."""
    return (server.get("display_name") or "").strip() or server.get("name") or f"#{server.get('id')}"


def client_kind_from_ua(user_agent: str) -> str:
    ua = (user_agent or "").lower()
    if "incy" in ua:
        return "incy"
    if "happ" in ua:
        return "happ"
    return "generic"


def client_supports_routing_header(user_agent: str) -> bool:
    """INCY и HAPP (форки одного клиента) читают HTTP-заголовок `routing`
    (профиль маршрутизации core/routing.json; схему ссылки клиент игнорирует —
    берёт часть после `://routing/…`). Vanilla xray (v2raytun/generic) заголовок
    не понимает — ему routing не шлём.

    Регресс (сен-2026): routing отдавался ТОЛЬКО при UA=happ, поэтому на INCY
    встроенная маршрутизация (DirectSites/ProxySites/geoip:ru) не применялась
    вообще. Теперь — обоим форкам."""
    return client_kind_from_ua(user_agent) in ("incy", "happ")


def subscription_button_urls(client_kind: str, support_bot_url: str,
                             vpn_bot_url: str, *, v2: bool,
                             legacy_url: str = "") -> dict:
    """Какие URL отдать в кнопки карточки подписки ПО ТИПУ КЛИЕНТА.

    Кнопки рисует сам VPN-клиент из HTTP-заголовков /sub:
      • `support-url`        → кнопка «Поддержка» (INCY/HAPP; v2raytun игнорит);
      • `announce-url`       → кликабельный текст-объявление. У форков INCY/HAPP
        это отдельная кнопка «Канал/Бот»; у vanilla v2raytun (client_kind=
        'generic') — ЕДИНСТВЕННАЯ бот-ссылка (support-url он не читает);
      • `banner-button-url`  → кнопка INCY-баннера (HWID-блок и т.п.).

    v2=True (новая раскладка):
      • «Поддержка» (support-url) → БОТ ПОДДЕРЖКИ;
      • «Канал/Бот» форков (announce-url у incy/happ) → ВПН-бот (как было);
      • announce-url у generic (v2raytun — его единственная бот-ссылка) →
        БОТ ПОДДЕРЖКИ (пользователь просил бот поддержки для v2raytun/HAPP);
      • banner → ВПН-бот.
    v2=False → всё = legacy_url (прежнее поведение, мгновенный откат).

    Чистая, тест=бой: и /sub, и тест зовут ровно её."""
    if not v2:
        return {"support": legacy_url, "announce": legacy_url, "banner": legacy_url}
    forks = client_kind in ("incy", "happ")
    return {
        "support": support_bot_url,
        "announce": vpn_bot_url if forks else support_bot_url,
        "banner": vpn_bot_url,
    }


def happ_sub_headers(raw) -> list[tuple[str, str]]:
    """Чистая: карта `{header: value}` управляющих параметров HAPP (happ.su →
    dev-docs/app-management: `xray-tun-enable`/`xray-tun-mtu`, `tun-type`,
    `custom-tunnel-config`, `mux-*`, `sniffing-enable`, …) → список (имя, значение)
    для /sub-ЗАГОЛОВКОВ HAPP-клиенту.
    MTU против дропа крупных UDP-пакетов в играх (QUIC ставит DF, не фрагментирует):
      • ДЕСКТОП, БЕЗ Provider ID — объект-значение `custom-tunnel-config`
        (раздел «Стандартные параметры»): {"custom-tunnel-config": {"mtu": 1400, ...}};
      • Android/iOS — `xray-tun-enable`+`xray-tun-mtu`, но это раздел «Управление
        настройками приложения» → ТРЕБУЕТ привязанный Provider ID (иначе игнор).

    `raw` — dict (если business_settings хранит объект) ИЛИ JSON-строка (env/escaped).
    Санитизация (анти-инъекция заголовков): только str→str, непустые, строго ASCII
    (HTTP-заголовок non-ASCII не несёт → отбрасываем), имя без пробелов/`:`/CR/LF,
    значение без CR/LF. Битьё / не-объект → []. Тест=бой."""
    if isinstance(raw, dict):
        m = raw
    elif isinstance(raw, str):
        try:
            m = json.loads(raw or "{}")
        except (ValueError, TypeError):
            return []
    else:
        return []
    if not isinstance(m, dict):
        return []
    out: list[tuple[str, str]] = []
    for k, v in m.items():
        name = str(k).strip()
        # Вложенный объект/массив (напр. custom-tunnel-config) → ВАЛИДНОЙ JSON-строкой
        # (не python-repr с одинарными кавычками); ensure_ascii — заголовок несёт ASCII.
        val = (json.dumps(v, separators=(",", ":"), ensure_ascii=True)
               if isinstance(v, dict | list) else str(v)).strip()
        if not name or not val or not name.isascii() or not val.isascii():
            continue
        if any(c in name for c in " \t\r\n:") or ("\r" in val) or ("\n" in val):
            continue
        out.append((name, val))
    return out


# Ключи xhttpSettings, которые можно переопределить из cdn_fronts.params
# (карточка фронта в админке) — так смену механизма обхода делают в UI, не в коде.
_XHTTP_OVERRIDABLE = {
    "mode", "path", "host", "xPaddingObfsMode", "xPaddingKey", "xPaddingHeader",
    "xPaddingMethod", "xPaddingPlacement", "uplinkHTTPMethod",
    "scMaxEachPostBytes", "scMinPostsIntervalMs", "scMaxBufferedPosts",
    # placement/схема packet-up. Эти поля origin-инбаунд НЕ задаёт (оставлены
    # пустыми) → клиент решает сам, поэтому их безопасно менять пер-фронт из params
    # (проверено вживую: uplinkHTTPMethod у инбаунда пуст, клиент шлёт свой — ок).
    "uplinkDataPlacement", "sessionIDPlacement", "seqPlacement",
}


def build_cdn_outbound(client_uuid: str, front_domain: str, *, tag: str,
                       path: str | None = None, uplink_method: str | None = None,
                       padding_key: str | None = None,
                       params: dict | None = None,
                       template_stream: dict | None = None) -> dict:
    """Синтетический клиентский outbound через CDN-фронт: VLESS + xhttp(packet-up)
    + TLS + padding + uplinkHTTPMethod (Phase 5). Тот же формат, что мы проверили
    вживую (Yandex CDN → origin → exit). Дефолты берутся из config.SUB_CDN_*,
    переопределяемы аргументами (uplink_method — per-front: OPTIONS/GET) и
    `params` (cdn_fronts.params: path/uplink/padding/sc* из карточки фронта в
    админке, поверх дефолтов — без хардкода механизма в коде).

    `template_stream` (CDN-шаблон, пара-блоб `cdn_templates.json.client_stream`) —
    если задан, streamSettings берётся ВЕРБАТИМ из него, подставляется только
    уникальное (адрес/uuid + xhttpSettings.host + tlsSettings.serverName +
    xhttpSettings.path per-exit); `params`/дефолты SUB_CDN_* игнорируются. Так
    механизм нода↔клиент берётся из ОДНОЙ записи и не разъезжается.

    Применяется двояко: как fallbackTag в build_profile (АВТО-резерв) и как
    единственный outbound в build_standalone_cdn_profile (СВОБОДА / origin-контейнер)."""
    # ── CDN-шаблон: client_stream вербатим (единый источник нода+клиент) ──
    if template_stream:
        ss = copy.deepcopy(template_stream)
        ss.setdefault("network", "xhttp")
        ss.setdefault("security", "tls")
        xh = ss.setdefault("xhttpSettings", {})
        xh["host"] = front_domain
        xh["path"] = path or xh.get("path") or config.SUB_CDN_XHTTP_PATH
        if ss.get("security") == "tls":
            ss.setdefault("tlsSettings", {})["serverName"] = front_domain
        return {
            "tag": tag,
            "protocol": "vless",
            "settings": {"vnext": [{
                "address": front_domain, "port": 443,
                "users": [{"id": client_uuid, "encryption": "none"}],
            }]},
            "streamSettings": ss,
        }
    p = params or {}
    path = p.get("path") or path or config.SUB_CDN_XHTTP_PATH
    uplink_method = p.get("uplink_method") or uplink_method or config.SUB_CDN_UPLINK_METHOD
    padding_key = p.get("padding_key") or padding_key or config.SUB_CDN_PADDING_KEY
    xhttp = {
        "mode": "packet-up",
        "path": path,
        "host": front_domain,
        "xPaddingObfsMode": True,
        "xPaddingKey": padding_key,
        "xPaddingHeader": "X-Cache",
        "xPaddingMethod": "tokenish",
        "xPaddingPlacement": "queryInHeader",
        "uplinkHTTPMethod": uplink_method,
        "scMaxEachPostBytes": config.SUB_CDN_SC_MAX_EACH_POST_BYTES,
        "scMinPostsIntervalMs": config.SUB_CDN_SC_MIN_POSTS_INTERVAL_MS,
        "scMaxBufferedPosts": config.SUB_CDN_SC_MAX_BUFFERED_POSTS,
    }
    # Прямые оверрайды механизма из карточки фронта (только известные ключи).
    for k, v in p.items():
        if k in _XHTTP_OVERRIDABLE and v is not None:
            xhttp[k] = v
    # xHTTP keepalive (extra.xmux) для CDN — ОТДЕЛЬНЫЙ флаг SUB_CDN_XHTTP_KEEPALIVE,
    # **дефолт OFF**: эталонная CDN-инструкция клиента идёт БЕЗ mux/xmux, и xmux
    # (мультиплекс/reuse) через CDN может мешать. Включать только как эксперимент.
    # setdefault: sc*/padding/uplink/path у CDN свои — НЕ трогаем.
    if getattr(config, "SUB_CDN_XHTTP_KEEPALIVE", False):
        xhttp.setdefault("scMaxConcurrentPosts",
                         _XHTTP_PACKET_UP_KEEPALIVE["scMaxConcurrentPosts"])
        xhttp.setdefault("extra", copy.deepcopy(_XHTTP_PACKET_UP_KEEPALIVE["extra"]))
    tls: dict = {"serverName": front_domain}
    # alpn — КЛИЕНТСКИЙ ALPN в ClientHello к CDN; origin-инбаунду совпадать НЕ
    # нужно, поэтому задаётся пер-фронт через params.alpn (список), без правки ноды.
    _alpn = p.get("alpn")
    if isinstance(_alpn, list) and _alpn:
        tls["alpn"] = _alpn
    # uTLS-фингерпринт (КЛИЕНТСКИЙ, ноде совпадать не нужно). Дефолт ПУСТО.
    # Приоритет: params.fingerprint (карточка фронта) > глобальный SUB_CDN_FINGERPRINT.
    # ⚠️ Пер-фронт вернули по запросу (осознанный ввод в UI). Помни про регресс `qq`:
    # если у фронта в params остался старый `fingerprint:"qq"` — он снова применится
    # (ломал HAPP на LTE). Держи в params только нужное значение или пусто.
    fp = (p.get("fingerprint") or getattr(config, "SUB_CDN_FINGERPRINT", "") or "").strip()
    if fp:
        tls["fingerprint"] = fp
    ss: dict = {
        "network": "xhttp",
        "security": "tls",
        "tlsSettings": tls,
        "xhttpSettings": xhttp,
    }
    # sockopt — КЛИЕНТСКИЕ TCP-опции соединения ДО CDN (tcpKeepAliveInterval/
    # tcpNoDelay и т.п.); тоже клиентские, ноде совпадать не нужно. params.sockopt
    # (dict) кладём как есть.
    _sockopt = p.get("sockopt")
    if isinstance(_sockopt, dict) and _sockopt:
        ss["sockopt"] = _sockopt
    return {
        "tag": tag,
        "protocol": "vless",
        "settings": {"vnext": [{
            "address": front_domain, "port": 443,
            "users": [{"id": client_uuid, "encryption": "none"}],
        }]},
        "streamSettings": ss,
    }


def build_standalone_cdn_profile(shown_name: str, cdn_outbound: dict,
                                 client_kind: str,
                                 happ_routing: dict | None = None,
                                 user_agent: str = "", keep_geo: bool = False) -> dict:
    """Контейнер СВОБОДА (Phase 5) — единственный outbound через CDN, БЕЗ
    observatory/balancer/пинга (прямой xHTTP). Правила routing.json уважаются, но
    Proxy-корзина уходит на CDN-outbound вместо balancer'а. Формат — JSON, как и
    остальные контейнеры (если тариф sub_format='json')."""
    # INCY показывает имя профиля из tag ПЕРВОГО outbound (у него нет `remarks`,
    # как в build_profile). Служебный "cdn-svoboda" → человекочитаемое имя
    # (display_name сервера), иначе клиент видел «cdn-svoboda». Прочие клиенты
    # (v2raytun/HAPP) читают имя из `remarks` — им tag не важен.
    cdn_tag = shown_name if client_kind == "incy" else cdn_outbound["tag"]
    hr = _routing_for_client(happ_routing, client_kind, user_agent, keep_geo)
    domain_strategy = (hr.get("DomainStrategy") or "").strip() or "AsIs"
    use_fakedns = _is_true(hr.get("FakeDNS"))
    dns_cfg = _happ_to_xray_dns(hr) or copy.deepcopy(_DNS)
    inbounds = inbounds_for(client_kind)
    service_outbounds: list[dict] = [
        {"tag": "direct", "protocol": "freedom"},
        {"tag": "block", "protocol": "blackhole"},
    ]
    # Корзины routing.json: balancerTag→outboundTag(cdn) — балансировщика тут нет.
    rules: list[dict] = []
    for r in _happ_to_xray_rules(hr):
        if r.get("balancerTag") == "balancer":
            r = {k: v for k, v in r.items() if k != "balancerTag"}
            r["outboundTag"] = cdn_tag
        rules.append(r)
    if use_fakedns:
        for inb in inbounds:
            sniff = inb.setdefault("sniffing", {"enabled": True, "destOverride": []})
            sniff["enabled"] = True
            do = list(sniff.get("destOverride") or [])
            if "fakedns" in do:
                do.remove("fakedns")
            do.insert(0, "fakedns")
            sniff["destOverride"] = do
        dns_srv = list(dns_cfg.get("servers") or [])
        if not any((s == "fakedns") or (isinstance(s, dict) and s.get("address") == "fakedns")
                   for s in dns_srv):
            dns_srv.insert(0, "fakedns")
        dns_cfg = {**dns_cfg, "servers": dns_srv}
        service_outbounds.append({"tag": "dns-out", "protocol": "dns"})
        rules.insert(0, {"type": "field", "port": 53, "outboundTag": "dns-out"})

    ob = copy.deepcopy(cdn_outbound)
    ob["tag"] = cdn_tag  # INCY: имя профиля = этот tag (см. выше)
    if client_kind == "incy":
        ob["meta"] = {"serverDescription": _project.title("server_description")}
    profile: dict = {
        "inbounds": inbounds,
        "routing": {
            "domainStrategy": domain_strategy,
            "rules": rules + [{"type": "field", "network": "tcp,udp", "outboundTag": cdn_tag}],
        },
        "outbounds": [ob] + service_outbounds,
        "dns": dns_cfg,
        "policy": _policy(),
    }
    if use_fakedns:
        profile["fakedns"] = copy.deepcopy(_FAKEDNS_POOL)
    _apply_log_level(profile)   # для ВСЕХ клиентов (дефолт none — логи не копятся)
    _apply_stats(profile)       # stats-движок только при SUB_JSON_CLIENT_STATS (дефолт off)
    if client_kind == "happ":
        profile["remarks"] = shown_name
        profile["meta"] = {"serverDescription": _project.title("server_description")}
    elif client_kind != "incy":
        profile["remarks"] = shown_name
    # Оверрайд скелета (СВОБОДА/origin): только ГЛОБАЛЬНЫЙ (overrides тут нет).
    if config.SUB_CONTAINER_OVERRIDE_ENABLED:
        apply_container_override(profile, _resolve_container_override(None))
    return profile


# Telegram — ЯВНЫЕ домены и CIDR (официальный https://core.telegram.org/resources/cidr.txt).
# Дублируют geosite:telegram/geoip:telegram в lifeline-routing (telegram_only): у форков
# INCY/HAPP geo-файлы бывают неполные/устаревшие → без явного списка TG (особенно MTProto,
# который ходит по IP DC, а не по домену) не матчится и уходит в direct → «TG не грузит».
# С явным списком TG матчится независимо от geo-файла клиента. Обновлять при смене cidr.txt.
_TELEGRAM_DOMAINS = ["domain:telegram.org", "domain:t.me", "domain:telegram.me"]
_TELEGRAM_CIDRS = [
    "91.105.192.0/23", "91.108.4.0/22", "91.108.8.0/22", "91.108.12.0/22",
    "91.108.16.0/22", "91.108.20.0/22", "91.108.56.0/22", "95.161.64.0/20",
    "149.154.160.0/20", "185.76.151.0/24",
    "2001:67c:4e8::/48", "2001:b28:f23c::/48", "2001:b28:f23d::/48",
    "2001:b28:f23f::/48", "2a0a:f280:203::/48",
]


def build_connection_profile(shown_name: str, uri: str, client_kind: str,
                             happ_routing: dict | None = None,
                             overrides: dict | None = None,
                             telegram_only: bool = False,
                             inbound_protocol: str | None = None,
                             user_agent: str = "", keep_geo: bool = False, *, prepared=None) -> dict | None:
    """Пулы v2: контейнер «пула подключений» — ЕДИНСТВЕННЫЙ outbound (одно
    подключение наименее нагруженного сервера пула), БЕЗ observatory/balancer/
    пинга (он не нужен на одном подключении). JSON-формат.

    telegram_only=True → lifeline-режим: клиентский routing «только Telegram →
    через это подключение, всё остальное → direct» (для paused/expired). ⚠ Это
    лишь UX/экономия — реальная защита от абуза = СЕРВЕРНЫЙ routing lifeline-
    инбаунда (только TG пропускать, остальное block), настраивается на ноде.

    overrides (пер-пул) влияют только на policy + routing_ref (балансировщика
    тут нет). None → глобальный конфиг. Возвращает None если uri не распарсился."""
    ob = copy.deepcopy(prepared) if prepared else uri_to_outbound(uri, tag="")
    if not ob:
        return None
    conn_tag = shown_name if client_kind == "incy" else (ob.get("protocol", "proxy") + "-0")
    ob["tag"] = conn_tag
    if client_kind == "incy":
        ob["meta"] = {"serverDescription": _project.title("server_description")}

    hr = _routing_for_client(happ_routing, client_kind, user_agent, keep_geo)
    domain_strategy = (hr.get("DomainStrategy") or "").strip() or "AsIs"
    use_fakedns = _is_true(hr.get("FakeDNS"))
    dns_cfg = _happ_to_xray_dns(hr) or copy.deepcopy(_DNS)
    inbounds = inbounds_for(client_kind)
    # Локальный слушатель контейнера пула: по умолчанию 'mixed' (SOCKS+HTTP из
    # _INBOUNDS). Пул может переопределить ('socks'/'http' — валидные xray-протоколы;
    # это ТОЛЬКО локальный inbound на 127.0.0.1, на транспорт подключения не влияет.
    # generic (vanilla v2raytun) → inbounds=[] → override ниже no-op (клиент сам).
    ibp = (inbound_protocol or "").strip().lower()
    if ibp and inbounds and inbounds[0].get("tag") == "mixed-in":
        inbounds[0]["protocol"] = ibp
    service_outbounds: list[dict] = [
        {"tag": "direct", "protocol": "freedom"},
        {"tag": "block", "protocol": "blackhole"},
    ]

    if telegram_only:
        # Lifeline: ТОЛЬКО Telegram через подключение, остальное — direct.
        # geosite/geoip:telegram зависят от geo-файлов КЛИЕНТА → дублируем ЯВНЫМ списком
        # доменов и CIDR Telegram (см. _TELEGRAM_*), чтобы TG матчился независимо от них.
        rules: list[dict] = [
            {"type": "field", "domain": ["geosite:telegram", *_TELEGRAM_DOMAINS],
             "outboundTag": conn_tag},
            {"type": "field", "ip": ["geoip:telegram", *_TELEGRAM_CIDRS],
             "outboundTag": conn_tag},
            {"type": "field", "network": "tcp,udp", "outboundTag": "direct"},
        ]
    else:
        # Обычный connection-пул: корзины routing.json (balancerTag→conn), финал
        # tcp,udp → conn (балансировщика нет — одно подключение).
        rules = []
        for r in _happ_to_xray_rules(hr):
            if r.get("balancerTag") == "balancer":
                r = {k: v for k, v in r.items() if k != "balancerTag"}
                r["outboundTag"] = conn_tag
            rules.append(r)
        rules.append({"type": "field", "network": "tcp,udp", "outboundTag": conn_tag})

    if use_fakedns:
        for inb in inbounds:
            sniff = inb.setdefault("sniffing", {"enabled": True, "destOverride": []})
            sniff["enabled"] = True
            do = list(sniff.get("destOverride") or [])
            if "fakedns" in do:
                do.remove("fakedns")
            do.insert(0, "fakedns")
            sniff["destOverride"] = do
        dns_srv = list(dns_cfg.get("servers") or [])
        if not any((s == "fakedns") or (isinstance(s, dict) and s.get("address") == "fakedns")
                   for s in dns_srv):
            dns_srv.insert(0, "fakedns")
        dns_cfg = {**dns_cfg, "servers": dns_srv}
        service_outbounds.append({"tag": "dns-out", "protocol": "dns"})
        rules.insert(0, {"type": "field", "port": 53, "outboundTag": "dns-out"})

    profile: dict = {
        "inbounds": inbounds,
        "routing": {"domainStrategy": domain_strategy, "rules": rules},
        "outbounds": [ob] + service_outbounds,
        "dns": dns_cfg,
        "policy": _policy(overrides),
    }
    if use_fakedns:
        profile["fakedns"] = copy.deepcopy(_FAKEDNS_POOL)
    _apply_log_level(profile)
    _apply_stats(profile)       # stats-движок только при SUB_JSON_CLIENT_STATS (дефолт off)
    if client_kind == "happ":
        profile["remarks"] = shown_name
        profile["meta"] = {"serverDescription": _project.title("server_description")}
    elif client_kind != "incy":
        profile["remarks"] = shown_name
    # Оверрайд скелета пула подключений: ГЛОБАЛЬНЫЙ + пер-пул (overrides['container_json']).
    if config.SUB_CONTAINER_OVERRIDE_ENABLED:
        apply_container_override(profile, _resolve_container_override(overrides))
    return profile


def split_routing_rules(extra_rules: list[dict], tcp_tag: str, udp_tag: str) -> list[dict]:
    """Чистая: правила роутинга ПАРНОГО (split) контейнера. block/direct из
    routing.json — как есть (их outboundTag block/direct валиден и тут); каждое
    PROXY-правило (balancerTag=='balancer' — в split балансировщика НЕТ) раздваивается
    по network: matchers на tcp → tcp_tag, на udp → udp_tag (позиция и приоритет над
    direct сохраняются). У proxy-правила с заданным network эмитим только совпавшую
    сторону. Финал — catch-all udp→udp_tag, tcp→tcp_tag (всё оставшееся по типу
    трафика). Тест=бой."""
    out: list[dict] = []
    for r in extra_rules or []:
        if r.get("balancerTag") == "balancer":
            base = {k: v for k, v in r.items() if k not in ("balancerTag", "network")}
            net = str(r.get("network") or "").lower()
            has_tcp = ("tcp" in net) if net else True
            has_udp = ("udp" in net) if net else True
            if has_tcp:
                out.append({**base, "network": "tcp", "outboundTag": tcp_tag})
            if has_udp:
                out.append({**base, "network": "udp", "outboundTag": udp_tag})
        else:
            out.append(r)
    out.append({"type": "field", "network": "udp", "outboundTag": udp_tag})
    out.append({"type": "field", "network": "tcp", "outboundTag": tcp_tag})
    return out


def build_split_profile(shown_name: str, uri_tcp: str | None, uri_udp: str | None,
                        client_kind: str, happ_routing: dict | None = None,
                        overrides: dict | None = None,
                        inbound_protocol: str | None = None,
                        user_agent: str = "", primary_udp: bool = False,
                        keep_geo: bool = False) -> dict | None:
    """ПАРНЫЙ (split) контейнер пула: tcp → подключение `uri_tcp`, udp → `uri_udp`,
    в ОДНОМ контейнере БЕЗ observatory/балансировщика (выбор по типу трафика
    детерминированный — пинговать нечего). Оба подключения — с ОДНОГО сервера
    (один exit-IP; важно для игр/анти-чита/голоса). Gate SUB_POOL_SPLIT_ENABLED — у
    вызывающего (web.py); сюда приходят уже выбранные ссылки.

    fail-soft: поднялась только ОДНА сторона → отдаём ОДИНОЧНЫЙ контейнер по ней
    (build_connection_profile) — клиент не остаётся без VPN. Обе пустые → None.
    overrides/inbound_protocol/happ_routing — как у build_connection_profile."""
    ob_tcp = uri_to_outbound(uri_tcp, tag="") if uri_tcp else None
    ob_udp = uri_to_outbound(uri_udp, tag="") if uri_udp else None
    if not ob_tcp and not ob_udp:
        return None
    if not ob_tcp or not ob_udp:
        # Одна сторона не распарсилась → одиночный контейнер по доступной.
        only = uri_tcp if ob_tcp else uri_udp
        return build_connection_profile(
            shown_name, only, client_kind, happ_routing=happ_routing,
            overrides=overrides, inbound_protocol=inbound_protocol,
            user_agent=user_agent, keep_geo=keep_geo)
    # Главная сторона (primary_udp → udp, иначе tcp) несёт имя (INCY читает из tag
    # ПЕРВОГО outbound, у него нет remarks) и идёт первой; вторичная — ASCII-тег.
    # Прочие клиенты берут имя из remarks. Правила роутинга ссылаются на теги ПО РОЛИ
    # (udp→udp_tag, tcp→tcp_tag), от порядка не зависят.
    if client_kind == "incy":
        if primary_udp:
            udp_tag, tcp_tag = shown_name, "tcp-out"
        else:
            tcp_tag, udp_tag = shown_name, "udp-out"
    else:
        tcp_tag, udp_tag = "tcp-out", "udp-out"
    ob_tcp["tag"] = tcp_tag
    ob_udp["tag"] = udp_tag
    if client_kind == "incy":
        ob_tcp["meta"] = {"serverDescription": _project.title("server_description")}
        ob_udp["meta"] = {"serverDescription": _project.title("server_description")}

    hr = _routing_for_client(happ_routing, client_kind, user_agent, keep_geo)
    domain_strategy = (hr.get("DomainStrategy") or "").strip() or "AsIs"
    use_fakedns = _is_true(hr.get("FakeDNS"))
    dns_cfg = _happ_to_xray_dns(hr) or copy.deepcopy(_DNS)
    inbounds = inbounds_for(client_kind)
    ibp = (inbound_protocol or "").strip().lower()
    if ibp and inbounds and inbounds[0].get("tag") == "mixed-in":
        inbounds[0]["protocol"] = ibp
    service_outbounds: list[dict] = [
        {"tag": "direct", "protocol": "freedom"},
        {"tag": "block", "protocol": "blackhole"},
    ]
    rules = split_routing_rules(_happ_to_xray_rules(hr), tcp_tag, udp_tag)
    if use_fakedns:
        for inb in inbounds:
            sniff = inb.setdefault("sniffing", {"enabled": True, "destOverride": []})
            sniff["enabled"] = True
            do = list(sniff.get("destOverride") or [])
            if "fakedns" in do:
                do.remove("fakedns")
            do.insert(0, "fakedns")
            sniff["destOverride"] = do
        dns_srv = list(dns_cfg.get("servers") or [])
        if not any((s == "fakedns") or (isinstance(s, dict) and s.get("address") == "fakedns")
                   for s in dns_srv):
            dns_srv.insert(0, "fakedns")
        dns_cfg = {**dns_cfg, "servers": dns_srv}
        service_outbounds.append({"tag": "dns-out", "protocol": "dns"})
        rules.insert(0, {"type": "field", "port": 53, "outboundTag": "dns-out"})

    # Порядок outbounds: главная сторона первой (INCY берёт имя/пинг из outbounds[0]).
    ordered = [ob_udp, ob_tcp] if primary_udp else [ob_tcp, ob_udp]
    profile: dict = {
        "inbounds": inbounds,
        "routing": {"domainStrategy": domain_strategy, "rules": rules},
        "outbounds": ordered + service_outbounds,
        "dns": dns_cfg,
        "policy": _policy(overrides),
    }
    if use_fakedns:
        profile["fakedns"] = copy.deepcopy(_FAKEDNS_POOL)
    _apply_log_level(profile)
    _apply_stats(profile)
    if client_kind == "happ":
        profile["remarks"] = shown_name
        profile["meta"] = {"serverDescription": _project.title("server_description")}
    elif client_kind != "incy":
        profile["remarks"] = shown_name
    # Оверрайд скелета (sniffing/log/policy): ГЛОБАЛЬНЫЙ + пер-пул (container_json).
    if config.SUB_CONTAINER_OVERRIDE_ENABLED:
        apply_container_override(profile, _resolve_container_override(overrides))
    return profile


def build_notice_profile(name: str, client_kind: str) -> dict:
    """Минимальный «уведомительный» JSON-контейнер: показывает имя (name) и никуда
    НЕ ведёт (весь трафик → blackhole). Для lifeline — фейковые «Пополните баланс»
    рядом с TG-каналом, чтобы paused/expired юзер точно заметил, что на паузе.
    Имя проставляется как у обычного контейнера (remarks для happ/v2raytun, tag
    outbound'а для incy)."""
    tag = name if client_kind == "incy" else "block"
    prof: dict = {
        "inbounds": inbounds_for(client_kind),
        "outbounds": [{"tag": tag, "protocol": "blackhole"}],
        "routing": {"rules": [{"type": "field", "network": "tcp,udp", "outboundTag": tag}]},
        "dns": copy.deepcopy(_DNS),
        "policy": _policy(None),
    }
    _apply_log_level(prof)
    _apply_stats(prof)          # stats-движок только при SUB_JSON_CLIENT_STATS (дефолт off)
    if client_kind == "happ":
        prof["remarks"] = name
        prof["meta"] = {"serverDescription": _project.title("server_description")}
    elif client_kind != "incy":
        prof["remarks"] = name
    return prof


def _apply_log_level(profile: dict) -> None:
    """Проставляет xray-поле `log` контейнеру по config.SUB_JSON_LOGLEVEL.
    Зовётся для ВСЕХ клиентов (incy/happ/v2raytun). Дефолт `none` — клиенту логи
    не нужны, а на устройстве они копились (особенно HAPP) и роняли старт ядра
    («пинг есть, инета нет»; чистка кэша не помогала, только полная очистка
    данных). Без явного `log` xray логирует как `warning` по умолчанию — поэтому
    ставим `none` явно. Пустое значение флага → поле `log` не добавляем."""
    lvl = (config.SUB_JSON_LOGLEVEL or "").strip()
    if lvl:
        profile["log"] = {"loglevel": lvl}


def _apply_stats(profile: dict) -> None:
    """Движок client-side статистики (`stats`-объект). Добавляется ТОЛЬКО при
    config.SUB_JSON_CLIENT_STATS (дефолт OFF). Off → клиенту не отдаём `stats`:
    статистика ему не нужна (трафик считает НОДА через xray API), а per-connection
    счётчики + policy.system.stats* грузят слабые устройства (HAPP). Зовётся для
    ВСЕХ клиентов (incy/happ/v2raytun). policy.system.stats* гасит _policy()."""
    if getattr(config, "SUB_JSON_CLIENT_STATS", False):
        profile["stats"] = {}


def _uri_remark(uri: str) -> str:
    """remark (fragment после #) из подписочного URI, urldecoded."""
    try:
        return urllib.parse.unquote(urllib.parse.urlparse(uri).fragment or "")
    except Exception:
        return ""


def build_subscription(groups: list[tuple[dict, list[str]]], client_kind: str,
                       happ_routing: dict | None = None,
                       cdn_ctx: dict | None = None,
                       origin_fronts: dict | None = None,
                       cdn_uuid: str | None = None,
                       bypass_ctx: dict | None = None,
                       pool_profiles: list[dict] | None = None,
                       server_overrides: dict | None = None,
                       user_agent: str = "", keep_geo: bool = False) -> list[dict]:
    """groups — [(server, uris)]. По контейнеру на сервер; пустые пропускаем.

    server_overrides — {server_id: пер-пул overrides} для ОБЫЧНЫХ контейнеров
    серверов, пришедших из регулярного (server) пула с заданной стратегией/
    observatory (см. pool_overrides.server_pool_override_map). Прокидывается в
    build_profile(overrides=…) → балансировщик контейнера берёт пер-пул стратегию
    вместо глобальной. Действует ТОЛЬКО на мультитранспортных серверах (где
    балансировщик вообще есть). None/нет записи → overrides=None → байт-в-байт
    прежняя выдача (additive, прода без пулов не касается).

    Если у нескольких серверов совпадает отображаемое имя — ВСЕ дубли получают
    числовой суффикс (два «Нидерланды» → «Нидерланды-1», «Нидерланды-2»), чтобы
    клиент не показывал одинаковые имена. Уникальные имена не трогаем.

    Phase 5 (обход, новая модель) — origin_fronts + cdn_uuid: карта
    {server_id: {front_domain, params}} для origin-нод тарифа (см.
    bypass.resolve_origin_fronts). Сервер из этой карты рендерится НЕ как обычный
    контейнер (его прямые ссылки бесполезны — инбаунд from-cdn без TLS), а как
    CDN-контейнер: единственный xHTTP-outbound через фронт, имя = display_name
    сервера (без хардкода «СВОБОДА»). Такие контейнеры уходят ВНИЗ подписки.
    Пусто → паритет (origin-нод в тарифе нет / фича off).

    cdn_ctx (dict) — СТАРАЯ модель обхода (АВТО-дубли/СВОБОДА по флагам тарифа);
    оставлена для обратной совместимости, но новый /sub использует origin_fronts.
    None/{} → полный паритет.

    happ_routing — распарсенный core/routing.json (см. load_routing_config).
    None → загружаем сами (одно чтение с диска на всю подписку, а не на каждый
    контейнер). Fail-soft: файла нет / битый → контейнеры собираются со
    встроенным routing/dns (как раньше)."""
    if happ_routing is None:
        happ_routing = load_routing_config()
    # Гео-матчеры для vanilla (generic) вырезаются В КАЖДОМ контейнер-билдере
    # (_routing_for_client), чтобы правило срабатывало на ВСЕХ путях — включая пулы
    # подключений, что собираются в web.py МИМО build_subscription. Здесь не трогаем.
    base_names = [server_shown_name(s) for s, _ in groups]
    counts = Counter(base_names)
    used: dict[str, int] = {}
    from stores.bypass import parse_conn_marker  # локально: без цикла импорта
    normals: list[dict] = []
    autos: list[dict] = []
    origins: list[dict] = []
    extra_simple: list[dict] = []   # | only / | double — отдельные простые контейнеры
    ofronts = origin_fronts or {}
    # Phase 5: cdn_ctx (dict) включает обход (старая модель). Ключи: uuid,
    # front_domain, built_in_reserve(bool), cdn_standalone(bool), auto_suffix,
    # svoboda_name, uplink_method, path/path_for(server)->str. None/{} → паритет.
    ctx = cdn_ctx or {}
    reserve_on = bool(ctx.get("built_in_reserve"))
    path_for = ctx.get("path_for")
    # Phase 5 (обход, per-exit модель по маркерам origin '| #id'): bypass_ctx =
    # {uuid, front_domain, front_params, auto_exits:{server_id:{path}},
    #  svoboda:{name,path}|None, auto_suffix, auto_suffix_by_server:{id:suffix}}.
    # АВТО-дубль делается ТОЛЬКО для серверов из auto_exits, fallback идёт через
    # КОНКРЕТНЫЙ origin-вход (свой path → выходной IP не меняется). СВОБОДА —
    # один контейнер по origin display_name из svoboda.path. Origin-ноды в groups
    # НЕ приходят (web.py их отсекает). None → per-exit модель выключена.
    bctx = bypass_ctx or {}
    b_auto = bctx.get("auto_exits") or {}
    b_suf = bctx.get("auto_suffix_by_server") or {}
    # path у per-exit модели — ПЕРСОНАЛЬНЫЙ (свой у каждого origin-входа), поэтому
    # из общих front_params его убираем, чтобы не перебил per-exit/svoboda path.
    b_fp = {k: v for k, v in (bctx.get("front_params") or {}).items() if k != "path"}
    # CDN-шаблон фронта (пара-блоб): задан → client_stream отдаётся вербатим,
    # b_fp/дефолты игнорируются (см. build_cdn_outbound). Один на bypass-фронт.
    b_tpl = bctx.get("template_stream")
    # Обход (АВТО-дубли / СВОБОДА / origin-CDN / «Тестирование») — свой routing-набор
    # (BYPASS_ROUTING_REF), чтобы его правила не совпадали с обычными контейнерами.
    # Пусто/нет файла → happ_routing (паритет).
    b_routing = bypass_routing_config(
        happ_routing, getattr(config, "BYPASS_ROUTING_REF", ""))
    # Пер-пул routing (routing_ref) для серверов регулярных пулов — мемо на вызов,
    # чтобы один файл грузился один раз, даже если его делят несколько серверов.
    _pool_routing_cache: dict = {}
    for (server, uris), base in zip(groups, base_names, strict=True):
        if counts[base] > 1:
            used[base] = used.get(base, 0) + 1
            name = f"{base}-{used[base]}"
        else:
            name = base
        # Новая модель: origin-нода → CDN-контейнер по display_name (в самый низ).
        of = ofronts.get(server.get("id")) if server else None
        if of and cdn_uuid and of.get("front_domain"):
            cdn_out = build_cdn_outbound(
                cdn_uuid, of["front_domain"], tag="cdn-origin",
                params=of.get("params"),
            )
            oprof = build_standalone_cdn_profile(
                name, cdn_out, client_kind, happ_routing=b_routing,
                user_agent=user_agent, keep_geo=keep_geo)
            if oprof:
                origins.append(oprof)
            continue
        # Маркеры в remark инбаундов: '| only' — не в контейнер, отдельным
        # простым подключением; '| double' — и в контейнер, и отдельным; иначе —
        # обычный. Имя отдельного = часть до '|'. (Variant A: отдельный простой
        # single-outbound контейнер, без observatory/балансировщика.)
        container_uris: list[str] = []
        for u in uris:
            mk = parse_conn_marker(_uri_remark(u))
            if mk["kind"] == "pool":
                # | pool: спец-подключение (напр. чисто-xHTTP для Gemini) — НЕ в
                # обычный контейнер и НЕ отдельным простым; показывается ТОЛЬКО
                # через пул подключений (см. api.web._pool_connection_profiles).
                continue
            if mk["kind"] == "only":
                _ob = uri_to_outbound(u, tag="conn")
                if _ob:
                    extra_simple.append(build_standalone_cdn_profile(
                        mk["name"], _ob, client_kind, happ_routing=happ_routing,
                        user_agent=user_agent, keep_geo=keep_geo))
            elif mk["kind"] == "double":
                container_uris.append(u)
                _ob = uri_to_outbound(u, tag="conn")
                if _ob:
                    extra_simple.append(build_standalone_cdn_profile(
                        mk["name"], _ob, client_kind, happ_routing=happ_routing,
                        user_agent=user_agent, keep_geo=keep_geo))
            else:
                container_uris.append(u)

        # Пер-пул overrides (стратегия/observatory/policy/container_json/routing_ref)
        # для сервера из регулярного пула. Нет записи → None → глобаль (прямые/вне-пула
        # серверы берут глобальные настройки). routing_ref грузит per-pool routing
        # (мемо); нет ref/файла → глобальный happ_routing (fail-soft).
        _sov = None
        _hr = happ_routing
        if server_overrides and server is not None:
            try:
                _sov = server_overrides.get(int(server.get("id")))
            except (TypeError, ValueError):
                _sov = None
            _ref = (str((_sov or {}).get("routing_ref") or "")).strip()
            if _ref:
                if _ref not in _pool_routing_cache:
                    _pool_routing_cache[_ref] = load_routing_config(_ref) or happ_routing
                _hr = _pool_routing_cache[_ref]
        prof = build_profile(name, container_uris, client_kind,
                             happ_routing=_hr, user_agent=user_agent,
                             keep_geo=keep_geo, overrides=_sov)
        if prof:
            normals.append(prof)
        # АВТО-дубль с CDN-резервом (fallbackTag, старая модель). Обходные —
        # отдельным списком, уходят ВНИЗ подписки (после всех обычных контейнеров).
        if reserve_on and ctx.get("uuid") and ctx.get("front_domain") and container_uris:
            cdn_out = build_cdn_outbound(
                ctx["uuid"], ctx["front_domain"], tag="cdn-reserve",
                path=(path_for(server) if callable(path_for) else ctx.get("path")),
                uplink_method=ctx.get("uplink_method"),
            )
            auto_name = f"{name}{ctx.get('auto_suffix', ' (АВТО)')}"
            auto_prof = build_profile(auto_name, container_uris, client_kind,
                                      happ_routing=b_routing, cdn_reserve=cdn_out,
                                      user_agent=user_agent, keep_geo=keep_geo)
            if auto_prof:
                autos.append(auto_prof)

        # Per-exit АВТО (bypass_ctx): дублируем сервер, если у origin есть вход,
        # выходящий через него (auto_exits). fallback — через КОНКРЕТНЫЙ вход
        # (свой path → тот же exit при failover). Приставка — per-node или общая.
        _bexit = b_auto.get(server.get("id")) if server else None
        # per-exit CDN (роли): свой front_domain/params/template на дубль; фолбэк —
        # общий фронт контейнера (bctx). Так 2 авто-дубля могут идти через 2 CDN.
        _bfd = (_bexit.get("front_domain") if _bexit else None) or bctx.get("front_domain")
        if (_bexit and bctx.get("uuid") and _bfd and container_uris):
            _bxfp = _bexit.get("front_params")
            _bxfp = ({k: v for k, v in _bxfp.items() if k != "path"}
                     if isinstance(_bxfp, dict) else b_fp)
            cdn_out = build_cdn_outbound(
                bctx["uuid"], _bfd, tag="cdn-reserve",
                path=_bexit.get("path"), params=_bxfp,
                template_stream=_bexit.get("template_stream") or b_tpl,
            )
            suf = b_suf.get(server.get("id")) or bctx.get("auto_suffix") or " (АВТО)"
            auto_prof = build_profile(f"{name}{suf}", container_uris, client_kind,
                                      happ_routing=b_routing, cdn_reserve=cdn_out,
                                      user_agent=user_agent, keep_geo=keep_geo)
            if auto_prof:
                autos.append(auto_prof)

    # Пулы v2 — порядок в подписке по ЗОНАМ (без ручного sort_order): внутри каждой
    # зоны первым идёт наименее нагруженный (сортировка уже в _resolve_servers):
    #   зона 1 — основные пулы / прямые серверы (normals);
    #   зона 2 — пулы подключений (pool_profiles — готовые доп-контейнеры из web.py:
    #            одно подключение наименее нагруженного сервера пула, без observatory);
    #   зона 3 — АВТО-дубли обхода (autos), если есть в тарифе;
    #   зона 4 — origin-СВОБОДА (origins + per-exit СВОБОДА ниже), если есть.
    # extra_simple (кастомные «| only» контейнеры) — в самом конце. Пусто → паритет.
    out = normals + list(pool_profiles or []) + autos + origins + extra_simple
    # Per-exit СВОБОДА (bypass_ctx): один контейнер по origin display_name.
    _sv = bctx.get("svoboda")
    if _sv and bctx.get("uuid") and bctx.get("front_domain") and _sv.get("path"):
        sv_out = build_cdn_outbound(
            bctx["uuid"], bctx["front_domain"], tag="cdn-svoboda",
            path=_sv.get("path"), params=b_fp, template_stream=b_tpl,
        )
        out.append(build_standalone_cdn_profile(
            _sv.get("name") or "СВОБОДА", sv_out, client_kind,
            happ_routing=b_routing, user_agent=user_agent, keep_geo=keep_geo))
    # Per-exit «Тестирование» (bypass_ctx.testing): по контейнеру на КАЖДЫЙ
    # тестируемый фронт origin-ноды (bypass.testing_front_containers). Механизм —
    # свой у каждого (front_params), path — общий exit-вход (как у СВОБОДЫ),
    # поэтому 'path' из front_params убираем, чтобы не перебил его. Тестовые
    # фронты в АВТО/СВОБОДУ НЕ попадают (split_fronts_by_testing на входе).
    for _t in (bctx.get("testing") or []):
        # test_uuid (фикс-UUID теста) важнее UUID устройства: контейнер идёт под ним,
        # а его держит на тест-инбаунде владелец (1 клиент = тест). Пусто → UUID устройства.
        _tuuid = _t.get("uuid") or bctx.get("uuid")
        if not (_tuuid and _t.get("front_domain") and _t.get("path")):
            continue
        _tp = {k: v for k, v in (_t.get("front_params") or {}).items() if k != "path"}
        t_out = build_cdn_outbound(
            _tuuid, _t["front_domain"], tag="cdn-testing",
            path=_t["path"], params=_tp, template_stream=_t.get("template_stream"))
        out.append(build_standalone_cdn_profile(
            _t.get("name") or "Тестирование", t_out, client_kind,
            happ_routing=b_routing, user_agent=user_agent, keep_geo=keep_geo))
    # СВОБОДА — одна запись в самом низу (чистый CDN, старая модель по флагу).
    if ctx.get("cdn_standalone") and ctx.get("uuid") and ctx.get("front_domain"):
        svoboda_out = build_cdn_outbound(
            ctx["uuid"], ctx["front_domain"], tag="cdn-svoboda",
            path=ctx.get("path"), uplink_method=ctx.get("uplink_method"),
        )
        out.append(build_standalone_cdn_profile(
            ctx.get("svoboda_name", "СВОБОДА"), svoboda_out, client_kind,
            happ_routing=b_routing, user_agent=user_agent, keep_geo=keep_geo))
    return out
