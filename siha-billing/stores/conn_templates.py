"""3x-ui template helpers adapted from f2f932e. Only JSON subscriptions are emitted."""

import json
import re

_TPL_MARKER_RE = re.compile(r"@tpl(\d+)")


def normalize_label(s) -> str:
    """Нормализовать метку флага: трим, схлоп пробелов, кап 128. Пусто → ''."""
    return " ".join(str(s or "").split())[:128]


def flag_emoji(label) -> str:
    """Ведущий ЭМОДЗИ метки (флаг-эмодзи или любой символ-эмодзи), напр. «🇳🇱 Нидерланды» → «🇳🇱».
    Берём первый токен до пробела и считаем эмодзи, если его первый код ≥ 0x2100 (выше латиницы/
    кириллицы — эмодзи/региональные индикаторы/дингбаты). Текст без эмодзи → ''. Чистая."""
    tok = (normalize_label(label).split(" ", 1) or [""])[0]
    return tok if tok and ord(tok[0]) >= 0x2100 else ""


def flag_code(label) -> str:
    """2-буквенный КОД страны из флаг-эмодзи метки (региональные индикаторы → буквы), напр.
    «🇳🇱 …» → «NL», «🇱🇻 …» → «LV». Не флаг (📄 и т.п.) / не 2 буквы → ''. Чистая (для `[flag-tag]`)."""
    out = []
    for ch in flag_emoji(label):
        o = ord(ch)
        if 0x1F1E6 <= o <= 0x1F1FF:  # 🇦..🇿 региональные индикаторы
            out.append(chr(o - 0x1F1E6 + ord("A")))
    return "".join(out) if len(out) == 2 else ""


def pick_flag(flags: list, choice) -> str | None:
    """Выбрать метку по 1-based номеру из списка (как видит пользователь в меню ноды).
    `flags` — список dict с ключом label ИЛИ список строк. Нечисло/вне диапазона → None.
    Чистая: нода шлёт номер, но имя РЕЗОЛВИТ мастер (анти-инъекция произвольного текста —
    display_name берётся ТОЛЬКО из управляемого списка)."""
    s = str(choice if choice is not None else "").strip()
    if not s.isdigit():
        return None
    i = int(s)
    if i < 1 or i > len(flags or []):
        return None
    item = flags[i - 1]
    label = item.get("label") if isinstance(item, dict) else item
    return normalize_label(label) or None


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
    head = " ".join(head.split())  # схлоп пробелов + трим (emoji — один токен)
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
    return inb or tpl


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

    if sec == "reality":  # камуфляж: host/SNI трогаем ТОЛЬКО по явному SNI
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


def build_inbound_add_payload(
    spec: dict,
    name: str,
    template_id: int,
    emoji: str = "",
    code: str = "",
    node_domain: str = "",
    reality_sni=None,
) -> dict:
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
    stream = substitute_node_host(
        _copy.deepcopy(stream), node_domain, reality_sni, conn_remark=conn_display_name(name, code)
    )
    sniff = spec.get("sniffing") or {"enabled": False, "destOverride": []}

    def _as_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0

    payload = {
        "up": 0,
        "down": 0,
        "total": _as_int(spec.get("total")),  # лимит трафика — из шаблона (деф. 0)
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
    _skip = {
        "id",
        "clientStats",
        "client_stats",
        "userId",
        "user_id",
        "tag",
        "settings",
        "streamSettings",
        "stream_settings",
        "sniffing",
        "allocate",
        *payload,
    }
    for k, v in spec.items() if isinstance(spec, dict) else ():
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


META = {"enabled", "sort_order", "client_stream", "fp_rules", "remark"}


def validate_rules(rows):
    if not isinstance(rows, list) or len(rows) > 128:
        raise ValueError("Invalid rule list")
    seen = set()
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("fp"), list) or not r["fp"]:
            raise ValueError("Invalid fingerprint rule")
        pair = []
        for field in ("os", "app"):
            value = r.get(field, "*")
            if not isinstance(value, str) or not re.fullmatch(r"[\w.*-]{1,48}", value):
                raise ValueError("Invalid selector")
            pair.append(value.lower())
        if tuple(pair) in seen:
            raise ValueError("Duplicate rule")
        seen.add(tuple(pair))
        for item in r["fp"]:
            if (
                not isinstance(item, list)
                or len(item) != 2
                or not isinstance(item[0], str)
                or not re.fullmatch(r"[\w.-]{1,48}", item[0])
                or type(item[1]) is not int
                or not 1 <= item[1] <= 10000
            ):
                raise ValueError("Invalid weight")
    return parse_fp_rules(rows)


def client_only(obj):
    """Client overrides may never export panel key material to a subscription."""
    if not isinstance(obj, dict):
        raise ValueError("Expected streamSettings")
    stack = [obj]
    while stack:
        part = stack.pop()
        if isinstance(part, dict):
            if any(
                k.lower().replace("_", "")
                in {
                    "privatekey",
                    "keyfile",
                    "key",
                    "clients",
                    "password",
                    "apitoken",
                    "dialerproxy",
                }
                for k in part
            ):
                raise ValueError("Server-only settings")
            stack.extend(part.values())
        elif isinstance(part, list):
            stack.extend(part)
    return obj


def normalize_spec(obj):
    ok, reason, _ = validate_inbound_json(obj)
    if not ok or not isinstance(obj["protocol"], str):
        raise ValueError(reason)
    obj = dict(obj)
    for k in ("settings", "streamSettings", "stream_settings", "sniffing", "allocate"):
        if k not in obj:
            continue
        if isinstance(obj[k], str):
            obj[k] = json.loads(obj[k] or "{}")
        if not isinstance(obj[k], dict):
            raise ValueError("Invalid payload")
    for k in ("clientStats", "client_stats", "clients", "id", "userId", "user_id", "tag"):
        obj.pop(k, None)
    obj.setdefault("settings", {})["clients"] = []
    obj["client_stream"] = client_only(obj.get("client_stream", {}))
    obj["fp_rules"] = validate_rules(obj.get("fp_rules", []))
    obj["protocol"] = obj["protocol"].strip().lower()
    if not isinstance(obj.get("remark", ""), str) or "@tpl" in obj.get("remark", ""):
        raise ValueError("Invalid template name")
    return obj


def panel_payload(item, tid, row):
    flag = row.get("display_name", "")
    return build_inbound_add_payload(
        {k: v for k, v in item.items() if k not in META},
        item.get("remark") or item["protocol"],
        int(tid),
        flag_emoji(flag),
        flag_code(flag),
        row.get("client_host") or row["host"],
    )


async def client_templates(db):
    # Read only public overrides. Never attach server specs or panel keys to a Source.
    rows = await db.fetch("""SELECT name,settings->'client_stream' AS stream,settings->'fp_rules' AS rules
                           FROM imperia_node_catalog WHERE kind='inbound' AND settings->'enabled' IS DISTINCT FROM 'false'::jsonb""")
    fallback = await db.fetchval("""SELECT settings->'rules' FROM imperia_node_catalog
                                WHERE kind='fingerprint' AND name='default'""")
    result = {
        str(r["name"]): dict(
            stream=json.loads(r["stream"] or "{}"), rules=json.loads(r["rules"] or "[]")
        )
        for r in rows
    }
    result["0"] = {"rules": json.loads(fallback or "[]")}
    return result


async def personalize(conn, sources, ua):
    """Resolve each template once per request. Shared counters survive multiple workers."""
    os = os_from_ua(ua)
    ua = ua.lower()[:512]
    app = next(
        (
            a
            for a in (
                "happ",
                "incy",
                "v2raytun",
                "v2rayng",
                "v2rayn",
                "nekobox",
                "streisand",
                "hiddify",
                "sing-box",
            )
            if a in ua
        ),
        "*",
    )
    chosen = {}
    scopes = {}
    for source in sources:
        profile = source.profile
        if app == "happ" and source.pool.get("observatory_interval_happ"):
            source.pool["observatory_interval"] = source.pool["observatory_interval_happ"]
        templates = profile.get("templates", {})
        if not templates:
            continue
        tids = {"0"} | {
            str(r.get("template_id") or template_id_from_remark(r.get("remark")) or 0)
            for r in profile.get("inbounds", [])
        }
        if profile.get("bridge_template"):
            tids.add(profile["bridge_template"])
        for tid in tids:
            rule = match_fp_rule(templates.get(tid, {}).get("rules", []), os, app)
            if not rule:
                continue
            scopes[tid] = rule
    if not scopes:
        return
    for tid, counter in await conn.fetch(
        """
        INSERT INTO imperia_node_catalog AS c(kind,name,settings)
        SELECT 'fp_counter',name,'1'::jsonb FROM unnest($1::text[]) name ORDER BY name
        ON CONFLICT(kind,name) DO UPDATE SET settings=to_jsonb((c.settings::bigint+1)%1000000000000)
        RETURNING name,settings::bigint""",
        [f"{k}/{os}/{app}" for k in scopes],
    ):
        key = tid.partition("/")[0]
        chosen[key] = fp_pick(scopes[key], counter - 1)
    for source in sources:
        source.profile["fingerprints"] = chosen
