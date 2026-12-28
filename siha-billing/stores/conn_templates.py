"""conn_templates.py — «Шаблоны подключений»: инбаунд-спеки, которые мастер отдаёт ноде,
а нода создаёт как инбаунды через 3x-ui API (`POST /panel/api/inbounds/add`). Плюс
ПЕР-ШАБЛОН fp-конструктор: на /sub fp (uTLS-отпечаток) подменяется ПО UA устройства
взвешенным round-robin (перевыбор на каждый запрос, поверх кэша — тело не пересобирается).

Чистые функции (тест=бой) — вся логика маркера/матча/round-robin БЕЗ БД/сети; боевой путь
(xray_json рендер + web отдача) зовёт именно их. DB-часть — тонкий CRUD.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import urllib.parse

log = logging.getLogger(__name__)

# Маркер «этот инбаунд создан из шаблона N» в remark инбаунда (ставит apply-templates /
# кнопка «Применить шаблоны»). По нему /sub находит fp-правила шаблона. Не коллизится с
# exit-маркером обхода `| #<id>` (другой символ).
_TPL_MARKER_RE = re.compile(r"@tpl(\d+)")


def template_id_from_remark(remark) -> int | None:
    """id шаблона из remark инбаунда (`<имя> | @tpl5` → 5). Нет маркера / мусор → None.
    Чистая."""
    m = _TPL_MARKER_RE.search(str(remark or ""))
    if not m:
        return None
    try:
        return int(m.group(1))
    except (TypeError, ValueError):
        return None


def make_remark(name: str, template_id: int) -> str:
    """Remark инбаунда с маркером шаблона: `<имя> | @tpl<id>`. Имя трезвим/обрезаем."""
    nm = (str(name or "").strip() or "tpl")[:200]
    return f"{nm} | @tpl{int(template_id)}"


def build_remark(name: str, template_id: int, emoji: str = "", code: str = "") -> str:
    """Remark подключения с ФЛАГОМ сервера: `<emoji> <имя> | @tpl<id>`. В имени плейсхолдер
    `[flag-tag]` заменяется КОДОМ страны флага (NL/LV…); пустой код → плейсхолдер убирается.
    Пробелы схлопываются, трим. Нет emoji → как `make_remark` (без префикса). Так КАЖДОЕ
    создаваемое подключение несёт флаг выбранного сервера. Чистая (тест=бой)."""
    base = str(name or "").replace("[flag-tag]", str(code or ""))
    head = f"{emoji} {base}" if emoji else base
    head = " ".join(head.split())           # схлоп пробелов + трим (emoji — один токен)
    return make_remark(head or "tpl", template_id)


def parse_fp_rules(raw) -> list[dict]:
    """fp_rules_json (строка|list) → нормализованный список правил
    `[{"os": "...", "app": "...", "fp": [["chrome", 3], ...]}]`. Мусор/пусто → []. Чистая."""
    if isinstance(raw, str):
        if not raw.strip():
            return []
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return []
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for r in raw:
        if not isinstance(r, dict):
            continue
        os_v = str(r.get("os") or "*").strip().lower() or "*"
        app_v = str(r.get("app") or "*").strip().lower() or "*"
        fp_raw = r.get("fp") or []
        fp: list[list] = []
        if isinstance(fp_raw, list):
            for item in fp_raw:
                # допускаем ["chrome", 3] | {"fp":"chrome","weight":3} | "chrome"
                if isinstance(item, list | tuple) and item:
                    name = str(item[0]).strip()
                    try:
                        w = int(item[1]) if len(item) > 1 else 1
                    except (TypeError, ValueError):
                        w = 1
                elif isinstance(item, dict):
                    name = str(item.get("fp") or item.get("name") or "").strip()
                    try:
                        w = int(item.get("weight", 1))
                    except (TypeError, ValueError):
                        w = 1
                else:
                    name, w = str(item).strip(), 1
                if name:
                    fp.append([name, max(0, w)])
        if fp:
            out.append({"os": os_v, "app": app_v, "fp": fp})
    return out


def match_fp_rule(rules: list[dict], os: str, app: str) -> list | None:
    """Выбрать fp-список для (os, app): конкретный > `*` (приоритет os важнее app). Нет
    совпадения → None. rules — уже нормализованные (parse_fp_rules). Чистая."""
    os_n = str(os or "*").strip().lower() or "*"
    app_n = str(app or "*").strip().lower() or "*"
    best = None
    best_score = -1
    for r in rules:
        r_os, r_app = r.get("os", "*"), r.get("app", "*")
        if r_os not in (os_n, "*"):
            continue
        if r_app not in (app_n, "*"):
            continue
        score = (2 if r_os == os_n else 0) + (1 if r_app == app_n else 0)
        if score > best_score:
            best, best_score = r, score
    return (best or {}).get("fp") if best else None


def fp_pick(fp_list: list, counter: int) -> str | None:
    """Взвешенный round-robin: `[["chrome",3],["qq",1]]`, counter=0..3 → chrome,chrome,
    chrome,qq (затем по кругу). Пусто/нулевые веса → первый fp или None. Чистая (тест=бой)."""
    if not fp_list:
        return None
    total = sum(max(0, int(w)) for _, w in fp_list)
    if total <= 0:
        return str(fp_list[0][0])
    pos = int(counter) % total
    acc = 0
    for name, w in fp_list:
        acc += max(0, int(w))
        if pos < acc:
            return str(name)
    return str(fp_list[-1][0])


def validate_inbound_json(raw) -> tuple[bool, str, dict]:
    """Проверить универсальный блоб шаблона (payload инбаунда). Парсится как JSON-объект,
    есть protocol и валидный port. clients форсим пустым (клиентов вешает биллинг). Возвращает
    (ok, error, parsed). Чистая."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except (ValueError, TypeError) as e:
            return False, f"не JSON: {e}", {}
    if not isinstance(raw, dict) or not raw:
        return False, "пустой/не объект", {}
    proto = str(raw.get("protocol") or "").strip().lower()
    if not proto:
        return False, "нет protocol", {}
    try:
        port = int(raw.get("port") or 0)
    except (TypeError, ValueError):
        return False, "port не число", {}
    if not (1 <= port <= 65535):
        return False, "port вне 1..65535", {}
    return True, "", raw


# ════════════ Правка подключения в ШАБЛОНЕ (по маркеру @tpl) ════════════
# Клиентская правка streamSettings задаётся В ШАБЛОНЕ (источник истины), а у инбаунда —
# режим наследования. Резолв по @tpl (не по транспорту) → нет двусмысленности при двух
# инбаундах одного транспорта.
CLIENT_STREAM_MODES = ("manual", "template", "default")  # пер-инбаунд режимы (NULL=легаси)


def resolve_client_stream(mode, inbound_cs, template_cs, has_tpl: bool) -> str | None:
    """Эффективная клиентская правка streamSettings инбаунда (источник):
      • mode='default'  → None (нода-дефолт, игнор шаблона);
      • mode='manual'   → пер-инбаунд правка (inbound_cs);
      • mode='template' → правка ШАБЛОНА (template_cs), только если у инбаунда есть @tpl;
      • mode=NULL/легаси → manual-правка приоритетна, иначе наследуем шаблон при @tpl.
    Пусто/None → None (нода-дефолт). Чистая (тест=бой)."""
    m = (mode or "").strip().lower()
    inb = (inbound_cs or "").strip() or None
    tpl = ((template_cs or "").strip() or None) if has_tpl else None
    if m == "default":
        return None
    if m == "manual":
        return inb
    if m == "template":
        return tpl
    return inb or tpl        # NULL / легаси: своя правка важнее, иначе шаблон


def validate_client_stream_json(raw) -> tuple[bool, str, str]:
    """Проверить правку client_stream_json (шаблона/инбаунда): пусто = сброс → (True,'',''),
    иначе JSON-ОБЪЕКТ (streamSettings). Возвращает (ok, error, normalized_str). Чистая."""
    if raw is None:
        return True, "", ""
    s = (raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)).strip()
    if not s:
        return True, "", ""
    try:
        obj = json.loads(s)
    except (ValueError, TypeError) as e:
        return False, f"не JSON: {e}", ""
    if not isinstance(obj, dict):
        return False, "не объект (ждём streamSettings {...})", ""
    return True, "", json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


# ════════════ serve-time подмена fp ПО УСТРОЙСТВУ (поверх кэша, per-request) ════════════

def _link_fp(link: str) -> str:
    """Текущий НЕПУСТОЙ fp из query ссылки, иначе '' (hysteria/none его не несут). Fail-soft → ''."""
    try:
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(link).query, keep_blank_values=True))
        return q.get("fp") or ""
    except Exception:            # noqa: BLE001 — fail-soft
        return ""


def _set_fp_in_link(link: str, fp: str) -> str:
    """ЗАМЕНИТЬ `fp=<fp>` в query vless/trojan-ссылки, не трогая остальное."""
    try:
        parts = urllib.parse.urlsplit(link)
        q = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
        if q.get("fp") == fp:
            return link
        q["fp"] = fp
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path,
             urllib.parse.urlencode(q), parts.fragment))
    except Exception:            # noqa: BLE001 — fail-soft, вернём как есть
        return link


def _apply_fp_plain(body: str, pick) -> str:
    """PLAIN-подписка = base64(ссылки через \\n). Для каждой ссылки: template_id из #remark →
    pick(tid) → ЗАМЕНИТЬ fp. fp трогаем ТОЛЬКО там, где он УЖЕ задан непустым (hysteria/none его
    не несут → НЕ трогаем и счётчик round-robin НЕ двигаем). decode→replace→encode. Не base64 /
    нет замен → тело как есть."""
    try:
        raw = base64.b64decode(body, validate=False)
        text = raw.decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return body
    lines, changed = [], False
    for line in text.split("\n"):
        if "://" not in line or not _link_fp(line):
            # нет ссылки / нет непустого fp → не fp-несущее подключение: pick НЕ зовём.
            lines.append(line)
            continue
        frag = line.split("#", 1)[1] if "#" in line else ""
        fp = pick(template_id_from_remark(urllib.parse.unquote(frag)))
        if fp:
            nl = _set_fp_in_link(line, fp)
            changed = changed or (nl != line)
            lines.append(nl)
        else:
            lines.append(line)
    if not changed:
        return body
    return base64.b64encode("\n".join(lines).encode("utf-8")).decode("ascii")


def _apply_fp_json(body: str, pick) -> str:
    """JSON-подписка: у каждого outbound по его tag (= remark с @tpl) берём pick(tid) и
    ЗАМЕНЯЕМ fingerprint в tlsSettings/realitySettings. fp ставим ТОЛЬКО там, где он УЖЕ задан
    НЕПУСТЫМ (uTLS-fp несут vless tls/reality; hysteria и security=none его НЕ имеют — их НЕ
    трогаем и счётчик round-robin на них НЕ двигаем). Не JSON / нет замен → тело как есть."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return body
    containers = data if isinstance(data, list) else [data]
    changed = False
    for c in containers:
        if not isinstance(c, dict):
            continue
        for ob in (c.get("outbounds") or []):
            if not isinstance(ob, dict):
                continue
            ss = ob.get("streamSettings")
            if not isinstance(ss, dict):
                continue
            # Секции с УЖЕ ЗАДАННЫМ непустым fingerprint. Пусто/нет fingerprint (hysteria,
            # security=none) → это не fp-несущее подключение: pick НЕ зовём, счётчик round-robin
            # НЕ двигаем (позиции = только реальные fp-подключения, в порядке тела). fp НЕ
            # добавляем туда, где ноды его не ставили.
            secs = [ss[k] for k in ("tlsSettings", "realitySettings")
                    if isinstance(ss.get(k), dict) and ss[k].get("fingerprint")]
            if not secs:
                continue
            fp = pick(template_id_from_remark(ob.get("tag") or ""))
            if not fp:
                continue
            for sec in secs:
                if sec.get("fingerprint") != fp:
                    sec["fingerprint"] = fp
                    changed = True
    if not changed:
        return body
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


# Поля host/SNI в streamSettings, ссылающиеся на СОБСТВЕННЫЙ домен ноды (не на камуфляж):
# ws host / xhttp host / http host[] / tls serverName (TLS и hysteria) / grpc authority /
# externalProxy[].dest+sni. При ПЕРЕНОСЕ шаблона на другую ноду в них зашит домен ИСХОДНОЙ
# ноды (www.appaz.xyz / socket.appaz.xyz / appaz.xyz) → подставляем домен ЭТОЙ ноды, иначе
# рукопожатие/SNI не совпадёт с сертом ноды. REALITY (`realitySettings.serverNames`/`dest`) —
# это КАМУФЛЯЖ (внешний сайт, одинаков на всех нодах), НЕ домен ноды: НЕ трогаем, только по
# явному reality_sni (владелец решил переопределить вручную).
def conn_display_name(name, code="") -> str:
    """ЧИСТОЕ имя подключения (для `externalProxy[].remark`): имя шаблона с плейсхолдером
    `[flag-tag]`→КОД страны, схлоп пробелов, БЕЗ эмодзи-флага и БЕЗ маркера `| @tpl`. Напр.
    `[flag-tag] xHTTP`+code=NL → `NL xHTTP`; `xHTTP` → `xHTTP`. Чистая (тест=бой)."""
    base = str(name or "").replace("[flag-tag]", str(code or ""))
    return " ".join(base.split())


def substitute_node_host(stream, node_domain, reality_sni=None, conn_remark=None):
    """streamSettings (dict) ← домен ЭТОЙ ноды во все host/SNI-поля (кроме reality-камуфляжа).
    conn_remark (не None) → проставляем его в `externalProxy[].remark` (ЧИСТОЕ имя подключения,
    чтобы 3x-ui не показывал протухший remark прошлого шаблона). Мутирует и возвращает dict.
    Пустой node_domain → host/SNI не трогаем, но remark всё равно ставим. Чистая (тест=бой).
    Зеркало нода-`apply-templates.sh substitute_node_host` (jq)."""
    if not isinstance(stream, dict):
        return stream
    nd = str(node_domain or "").strip()
    sec = str(stream.get("security") or "none").strip().lower()

    def _swap(d, key):
        if nd and isinstance(d, dict) and isinstance(d.get(key), str) and d[key].strip():
            d[key] = nd

    def _set_ep_remark():
        if conn_remark is None:
            return
        ep = stream.get("externalProxy")
        if isinstance(ep, list):
            for e in ep:
                if isinstance(e, dict):
                    e["remark"] = str(conn_remark)

    if sec == "reality":                               # камуфляж: host/SNI трогаем ТОЛЬКО по явному SNI
        rs = stream.get("realitySettings")
        if reality_sni and isinstance(rs, dict):
            sni = str(reality_sni).strip()
            rs["serverNames"] = [sni]
            rs["dest"] = f"{sni}:443"
        _set_ep_remark()
        return stream
    ws = stream.get("wsSettings")
    if isinstance(ws, dict):
        _swap(ws, "host")
        _swap(ws.get("headers"), "Host")
    _swap(stream.get("xhttpSettings"), "host")
    _swap(stream.get("tlsSettings"), "serverName")
    _swap(stream.get("grpcSettings"), "authority")
    http = stream.get("httpSettings")
    if isinstance(http, dict) and nd:
        if isinstance(http.get("host"), list) and http["host"]:
            http["host"] = [nd]
        else:
            _swap(http, "host")
    ep = stream.get("externalProxy")
    if isinstance(ep, list):
        for e in ep:
            _swap(e, "dest")
            _swap(e, "sni")
    _set_ep_remark()
    return stream


def build_inbound_add_payload(spec: dict, name: str, template_id: int,
                              emoji: str = "", code: str = "",
                              node_domain: str = "", reality_sni=None) -> dict:
    """Универсальный блоб шаблона (spec) → payload для 3x-ui `POST /panel/api/inbounds/add`.
    3x-ui хранит settings/streamSettings/sniffing СТРОКАМИ (JSON) — сериализуем вложенные
    объекты. remark штампуем ФЛАГОМ сервера + маркером `@tpl<id>` (`build_remark`; по маркеру
    /sub находит fp-правила). Клиентов форсим пустыми (clients вешает биллинг), vless без
    decryption → "none". node_domain задан → host/SNI-поля stream → домен ЭТОЙ ноды
    (`substitute_node_host`; spec НЕ мутируем — работаем на копии). Чистая (тест=бой)."""
    import copy as _copy
    proto = str(spec.get("protocol") or "").strip().lower()
    settings = dict(spec.get("settings") or {})
    settings["clients"] = []
    if proto == "vless" and not settings.get("decryption"):
        settings["decryption"] = "none"
    stream = spec.get("streamSettings") or spec.get("stream_settings") or {}
    # host/SNI → домен ноды (если задан) + externalProxy.remark → ЧИСТОЕ имя подключения
    # (всегда, чтобы не висел протухший remark шаблона). spec НЕ мутируем (deepcopy).
    stream = substitute_node_host(_copy.deepcopy(stream), node_domain, reality_sni,
                                  conn_remark=conn_display_name(name, code))
    sniff = spec.get("sniffing") or {"enabled": False, "destOverride": []}

    def _as_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0

    payload = {
        "up": 0, "down": 0,
        "total": _as_int(spec.get("total")),          # лимит трафика — из шаблона (деф. 0)
        "remark": build_remark(name, template_id, emoji, code),
        "enable": True,
        "expiryTime": _as_int(spec.get("expiryTime")),
        "listen": str(spec.get("listen") or ""),
        "port": _as_int(spec.get("port")),
        "protocol": proto,
        "settings": json.dumps(settings, ensure_ascii=False),
        "streamSettings": json.dumps(stream, ensure_ascii=False),
        "sniffing": json.dumps(sniff, ensure_ascii=False),
    }
    if isinstance(spec.get("allocate"), dict):
        payload["allocate"] = json.dumps(spec["allocate"], ensure_ascii=False)
    # PASS-THROUGH ДОП-полей шаблона, которые 3x-ui ждёт в add-payload, но которые мы раньше
    # ДРОПали (напр. inbound-level «Сброс трафика» у форка — Никогда/Ежемесячно+день). Так
    # владелец задаёт их в JSON шаблона и они долетают до ноды. Исключаем панель-генерируемые
    # (id/clientStats/userId/tag) и уже выставленные выше (включая сериализованные объекты).
    _skip = {"id", "clientStats", "client_stats", "userId", "user_id", "tag",
             "settings", "streamSettings", "stream_settings", "sniffing", "allocate", *payload}
    for k, v in (spec.items() if isinstance(spec, dict) else ()):
        if k not in _skip:
            payload[k] = v
    return payload


def os_from_ua(user_agent: str) -> str:
    """ОС устройства, сделавшего /sub-запрос, из UA — для выбора fp-правила (одно тело
    подписки = много устройств, ОС берём у ТЕКУЩЕГО запроса, НЕ сохранённую при создании).
    android/ios/windows/macos/linux, иначе '*'. android проверяем до linux (Android-UA несёт
    'linux'), ios до macos ('ios' НЕ матчит 'macos' — нет 'i'). Чистая (тест=бой)."""
    ua = (user_agent or "").lower()
    if "android" in ua:
        return "android"
    if any(t in ua for t in ("iphone", "ipad", "ios")):
        return "ios"
    if any(t in ua for t in ("windows", "win64", "win32")):
        return "windows"
    if any(t in ua for t in ("macos", "mac os", "macintosh", "darwin")):
        return "macos"
    if "linux" in ua:
        return "linux"
    return "*"


def template_ids_in_body(body: str, fmt: str) -> set[int]:
    """Какие template_id встречаются в ГОТОВОМ теле /sub (0 = инбаунд без маркера @tpl →
    глобальный fp-fallback). Нужно вызывающему, чтобы ЗАРАНЕЕ (async) разрешить fp только
    для реально присутствующих шаблонов (один INCR Redis на шаблон), а потом синхронно
    подставить через apply_fp_per_device. Fail-soft → set(). Чистая (тест=бой)."""
    ids: set[int] = set()
    try:
        if fmt == "plain":
            text = base64.b64decode(body, validate=False).decode("utf-8")
            for line in text.split("\n"):
                if "://" in line:
                    frag = line.split("#", 1)[1] if "#" in line else ""
                    ids.add(template_id_from_remark(urllib.parse.unquote(frag)) or 0)
        elif fmt == "json":
            data = json.loads(body)
            for c in (data if isinstance(data, list) else [data]):
                if not isinstance(c, dict):
                    continue
                for ob in (c.get("outbounds") or []):
                    if isinstance(ob, dict) and isinstance(ob.get("streamSettings"), dict):
                        ids.add(template_id_from_remark(ob.get("tag") or "") or 0)
    except Exception:            # noqa: BLE001 — fail-soft
        return set()
    return ids


def fp_sequencer(rules_map: dict, os: str, app: str, start=None):
    """Построить STATEFUL `pick(template_id) -> fp|None` для apply_fp_per_device: счётчик
    round-robin ПЕР-КЛЮЧ (0 = глоб-fallback, tid = шаблон со СВОИМИ fp-правилами) и
    ПРОДВИГАЕТСЯ на КАЖДЫЙ вызов (= на каждое подключение) в порядке тела. Так разные
    outbound'ы подписки получают РАЗНЫЕ fp по весам: правило `chrome:3,qq:1,android:2` →
    подключения 0,1,2→chrome, 3→qq, 4,5→android. Маркер-подключение со своими fp-правилами
    использует свой счётчик (ИСКЛЮЧАЕТ глобальные); маркер БЕЗ своих правил → глобальный
    счётчик (ключ 0). Нет совпавшего правила для (os,app) → None (fp не трогаем, счётчик НЕ
    двигаем).

    `start(key) -> int` — СТАРТОВАЯ позиция round-robin для ключа (для вращения МЕЖДУ /sub:
    следующий /sub продолжает с места прошлого; None → 0 = детерминированно по позиции).
    Позиция подключения = `start(key) + локальный_индекс`. Экспонирует `pick.consumed`
    (dict key->сколько fp-несущих подключений прошло) — вызывающий сохраняет `start+consumed`
    в персистентный пер-(key,os,app) счётчик, чтобы роллинг пережил запрос. rules_map:
    {0|tid -> [нормализованные правила]} (parse_fp_rules). Чистая (тест=бой)."""
    start = start or (lambda _k: 0)
    counters: dict[int, int] = {}
    matched: dict[int, list | None] = {}

    def pick(template_id):
        # Ключ: свой у шаблона с правилами, иначе глобальный (0).
        key = int(template_id) if (template_id and int(template_id) in rules_map) else 0
        if key not in matched:
            matched[key] = match_fp_rule(rules_map.get(key) or [], os, app)
        fp_list = matched[key]
        if not fp_list:
            return None
        local = counters.get(key, 0)
        counters[key] = local + 1
        return fp_pick(fp_list, int(start(key)) + local)

    pick.consumed = counters   # key -> число пройденных подключений (для персиста роллинга)
    return pick


def apply_fp_per_device(body: str, fmt: str, pick) -> str:
    """Подменить fp ПО УСТРОЙСТВУ поверх ГОТОВОГО (кэшированного) тела /sub, per-request.
    fmt: 'plain' (base64 ссылок) | 'json'. `pick(template_id|None) -> fp|None` — STATEFUL
    замыкание вызывающего (обычно `fp_sequencer`): продвигает round-robin НА КАЖДЫЙ вызов
    (= на каждое подключение) → разные fp по подключениям в порядке тела. pick вернул None →
    fp не трогаем. Тело не пересобирается и на ноды не ходим. Fail-soft: любая ошибка →
    исходное тело. Чистая (DB — в rules_map, переданной в fp_sequencer; тест=бой)."""
    if not body:
        return body
    try:
        if fmt == "plain":
            return _apply_fp_plain(body, pick)
        if fmt == "json":
            return _apply_fp_json(body, pick)
    except Exception as e:       # noqa: BLE001 — никогда не ломаем выдачу /sub
        log.warning("apply_fp_per_device(%s) fail-soft: %s", fmt, e)
    return body


# ════════════════════════════ DB (тонкий CRUD) ════════════════════════════

_COLS = ("id", "name", "enabled", "is_fallback", "inbound_json", "fp_rules_json",
         "sort_order", "created_at", "updated_at")


async def list_templates(conn) -> list[dict]:
    """Все РЕАЛЬНЫЕ шаблоны (без fallback-строки), в порядке sort_order,id."""
    rows = await conn.fetch(
        "SELECT * FROM connection_templates WHERE NOT is_fallback "
        "ORDER BY sort_order, id")
    return [dict(r) for r in rows]


async def get_template(conn, template_id: int) -> dict | None:
    r = await conn.fetchrow("SELECT * FROM connection_templates WHERE id=$1",
                            int(template_id))
    return dict(r) if r else None


async def client_stream_map(conn) -> dict[int, str]:
    """{template_id: client_stream_json} для шаблонов с НЕПУСТОЙ правкой подключения.
    Используется в /sub для резолва правки инбаунда по маркеру @tpl (xray_api). Пустые —
    не включаем (резолв тогда вернёт None → нода-дефолт). fallback-строку пропускаем."""
    rows = await conn.fetch(
        "SELECT id, client_stream_json FROM connection_templates "
        "WHERE NOT is_fallback AND client_stream_json IS NOT NULL "
        "AND btrim(client_stream_json) <> ''")
    return {int(r["id"]): r["client_stream_json"] for r in rows}


async def enabled_inbound_specs(conn) -> list[dict]:
    """Список inbound_json (распарсенных) ВКЛючённых шаблонов — для раздачи ноде/кнопки.
    Каждый несёт свой id (чтобы проставить маркер @tpl<id>)."""
    rows = await conn.fetch(
        "SELECT id, name, inbound_json FROM connection_templates "
        "WHERE enabled AND NOT is_fallback ORDER BY sort_order, id")
    out = []
    for r in rows:
        ok, _err, spec = validate_inbound_json(r["inbound_json"])
        if ok:
            out.append({"id": int(r["id"]), "name": r["name"], "spec": spec})
    return out


async def fp_rules_for_template(conn, template_id: int | None) -> list[dict]:
    """fp-правила для инбаунда: по template_id (маркер @tpl) → правила шаблона; None/0 или
    нет шаблона → ГЛОБАЛЬНЫЙ fallback (строка is_fallback). Распарсенные (parse_fp_rules)."""
    if template_id:
        r = await conn.fetchrow(
            "SELECT fp_rules_json FROM connection_templates WHERE id=$1 AND NOT is_fallback",
            int(template_id))
        if r is not None:
            return parse_fp_rules(r["fp_rules_json"])
    r = await conn.fetchrow(
        "SELECT fp_rules_json FROM connection_templates WHERE is_fallback LIMIT 1")
    return parse_fp_rules(r["fp_rules_json"]) if r else []


async def save_template(conn, data: dict) -> int:
    """Создать/обновить шаблон. data: {id?, name, enabled?, inbound_json, fp_rules_json,
    sort_order?}. Возвращает id."""
    tid = data.get("id")
    name = (data.get("name") or "").strip()[:128]
    enabled = bool(data.get("enabled", True))
    inbound_json = data.get("inbound_json") or ""
    fp_rules_json = data.get("fp_rules_json") or ""
    client_stream_json = data.get("client_stream_json") or ""   # правка подключения шаблона
    sort_order = int(data.get("sort_order") or 0)
    if tid:
        await conn.execute(
            """UPDATE connection_templates
                  SET name=$1, enabled=$2, inbound_json=$3, fp_rules_json=$4,
                      sort_order=$5, client_stream_json=$6, updated_at=CURRENT_TIMESTAMP
                WHERE id=$7 AND NOT is_fallback""",
            name, enabled, inbound_json, fp_rules_json, sort_order,
            client_stream_json, int(tid))
        return int(tid)
    return int(await conn.fetchval(
        """INSERT INTO connection_templates
              (name, enabled, inbound_json, fp_rules_json, sort_order, client_stream_json)
           VALUES ($1,$2,$3,$4,$5,$6) RETURNING id""",
        name, enabled, inbound_json, fp_rules_json, sort_order, client_stream_json))


async def set_enabled(conn, template_id: int, enabled: bool) -> None:
    await conn.execute(
        "UPDATE connection_templates SET enabled=$1, updated_at=CURRENT_TIMESTAMP "
        "WHERE id=$2 AND NOT is_fallback", bool(enabled), int(template_id))


async def delete_template(conn, template_id: int) -> None:
    await conn.execute(
        "DELETE FROM connection_templates WHERE id=$1 AND NOT is_fallback", int(template_id))


async def get_fallback(conn) -> dict:
    """Строка глобального fp-fallback (создаёт пустую, если нет)."""
    r = await conn.fetchrow("SELECT * FROM connection_templates WHERE is_fallback LIMIT 1")
    if r:
        return dict(r)
    rid = await conn.fetchval(
        "INSERT INTO connection_templates (name, enabled, is_fallback, fp_rules_json) "
        "VALUES ('(global fp fallback)', FALSE, TRUE, '') RETURNING id")
    return {"id": int(rid), "is_fallback": True, "fp_rules_json": ""}


async def save_fallback(conn, fp_rules_json: str) -> None:
    """Сохранить глобальные fp-правила (upsert единственной fallback-строки)."""
    await get_fallback(conn)
    await conn.execute(
        "UPDATE connection_templates SET fp_rules_json=$1, updated_at=CURRENT_TIMESTAMP "
        "WHERE is_fallback", fp_rules_json or "")
