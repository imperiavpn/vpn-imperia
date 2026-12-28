"""node_enroll.py — саморегистрация ноды на мастере (эпик бек/exit, ноя-2026).

Нода в конце своего скрипта поднятия POST'ит на мастер:
  • /api/node/enroll-exit  — создать НОВУЮ карточку сервера ИЛИ изменить существующую по id
    (панель-креды host/port/base_path/api_token/ssh_port с самой ноды);
  • /api/node/enroll-bek   — прикрепить бек (egress-шлюз) к карточке exit по id
    (bek_host/bek_ssh_port → поля карточки) + поднять IPIP-туннель.

Здесь — ТОЛЬКО чистая валидация/нормализация payload (тест=бой). HTTP/БД/SSRF-guard/
крипто — в боевом хуке (api/web.py). SSRF-проверку host делает эндпоинт (не чистая)."""
from __future__ import annotations

import ipaddress


def _port(v, *, default=None):
    """Положительный int-порт 1..65535 или default (пусто/мусор)."""
    s = str(v if v is not None else "").strip()
    if not s.isdigit():
        return default
    n = int(s)
    return n if 1 <= n <= 65535 else default


def public_extra_ips(raw, exclude=()) -> list[str]:
    """Из строки `hostname -I` (IP через пробелы/запятые) → список ПУБЛИЧНЫХ IPv4,
    КРОМЕ `exclude` (главный host ноды, bek). Приватные/loopback/link-local/IPIP(10.x)
    отбрасываем (`ipaddress.is_global`). Дедуп, порядок сохранён. Чистая (тест=бой).
    Нужна, чтобы enroll заменил доп-IP карточки (`domain_pool`) на реальные IP ЭТОЙ ноды."""
    ex = {str(x or "").strip() for x in (exclude or ())}
    out: list[str] = []
    seen: set[str] = set()
    for tok in str(raw or "").replace(",", " ").split():
        tok = tok.strip()
        if not tok or tok in ex or tok in seen:
            continue
        try:
            ip = ipaddress.ip_address(tok)
        except ValueError:
            continue
        if ip.version == 4 and ip.is_global:      # только публичные IPv4 (не 10.x/172.16/192.168/IPIP)
            seen.add(tok)
            out.append(tok)
    return out


def parse_enroll_exit(payload: dict) -> tuple[bool, str, dict]:
    """Валидировать/нормализовать enroll-exit. mode: 'new' (создать карточку) | 'edit'
    (изменить по card_id). Обязательны host/port/api_token. Возвращает (ok, err, clean).
    clean: {mode, card_id, name, host, port, base_path, login, api_token, ssh_port}."""
    if not isinstance(payload, dict):
        return False, "payload не объект", {}
    mode = str(payload.get("mode") or "").strip().lower()
    if mode not in ("new", "edit"):
        return False, "mode: new|edit", {}
    card_id = None
    if mode == "edit":
        s = str(payload.get("card_id") or "").strip()
        if not s.isdigit() or int(s) <= 0:
            return False, "edit: нужен card_id (>0)", {}
        card_id = int(s)
    host = str(payload.get("host") or "").strip()
    if not host:
        return False, "нет host", {}
    port = _port(payload.get("port"))
    if port is None:
        return False, "port 1..65535", {}
    api_token = str(payload.get("api_token") or "").strip()
    if not api_token:
        return False, "нет api_token", {}
    name = str(payload.get("name") or "").strip()[:128] or host
    # flag_choice — НОМЕР выбранного при поднятии флага (клиентского имени) из списка
    # мастера. Мастер резолвит его в display_name через server_flags.pick_flag (строго из
    # управляемого списка — анти-инъекция произвольного текста). Пусто → имя не трогаем.
    flag_choice = str(payload.get("flag_choice") or "").strip()
    flag_choice = flag_choice if flag_choice.isdigit() else ""
    base_path = str(payload.get("base_path") or "").strip().strip("/")
    login = str(payload.get("login") or "admin").strip()[:64] or "admin"
    # client_host — ДОМЕН для клиентов (deploy $DOMAIN), ставится в карточку `client_host`.
    # Пусто → не трогаем. SSRF-проверку делает эндпоинт (как для host).
    client_host = str(payload.get("client_host") or "").strip().strip("/")[:255]
    # extra_ips — сырой `hostname -I` ноды; эндпоинт отфильтрует публичные (минус host/bek)
    # и ЗАМЕНИТ ими доп-IP карточки (domain_pool), убрав протухшие от прошлого владельца.
    extra_ips_raw = str(payload.get("extra_ips") or "").strip()[:512]
    clean = {
        "mode": mode, "card_id": card_id, "name": name, "flag_choice": flag_choice,
        "host": host, "port": port, "base_path": base_path, "login": login,
        "api_token": api_token, "ssh_port": _port(payload.get("ssh_port")),
        "client_host": client_host, "extra_ips_raw": extra_ips_raw,
    }
    if "panel_password" in payload:
        password = payload["panel_password"]
        if (not isinstance(password, str) or not 1 <= len(password) <= 1024
                or any(c in password for c in ("\0", "\r", "\n"))
                or payload.get("login") != login or not base_path):
            return False, "invalid_panel_access", {}
        clean["panel_password"] = password
    return True, "", clean


def parse_enroll_bek(payload: dict) -> tuple[bool, str, dict]:
    """Валидировать/нормализовать enroll-bek: прикрепить бек к карточке exit по card_id.
    Обязательны card_id (>0) и bek_host. Возвращает (ok, err, {card_id, bek_host, bek_ssh_port})."""
    if not isinstance(payload, dict):
        return False, "payload не объект", {}
    s = str(payload.get("card_id") or "").strip()
    if not s.isdigit() or int(s) <= 0:
        return False, "нужен card_id (>0)", {}
    bek_host = str(payload.get("bek_host") or "").strip()
    if not bek_host:
        return False, "нет bek_host", {}
    bek_name = str(payload.get("bek_name") or "").strip()[:128]  # техническое имя бека (hostname)
    return True, "", {"card_id": int(s), "bek_host": bek_host, "bek_name": bek_name,
                      "bek_ssh_port": _port(payload.get("bek_ssh_port"))}
