"""Часть 2 — сертификаты мастера для доменов подписки (фолбэк «CF→мастер»).

Чтобы при блокировке CDN можно было переназначить A-запись CDN-домена на мастер и
ссылка `https://<cdn-домен>/<SUB_PATH>/<id>` продолжила работать, у мастера должен быть
валидный сертификат на `<cdn-домен>`. Nginx держит несколько сертов через ОТДЕЛЬНЫЕ
`server{}`-блоки по `server_name` (SNI) — по файлу на домен, изолированно от основного
site-config (его не трогаем).

Здесь — ЧИСТЫЕ функции (валидация домена + рендер server-блока), тестируемые офлайн.
Привилегированную часть (certbot + установка файла + `nginx -t` + reload/откат) делает
`scripts/issue_sub_cert.sh` на мастере; бэкенд рендерит блок этой функцией и передаёт
скрипту. Тест = бой: и админ-эндпоинт, и тест зовут ровно `nginx_server_block`.
"""
from __future__ import annotations


def valid_domain(d: str) -> str:
    """Нормализованный хост (буквы/цифры/.-, 1..253, с точкой, не IP-подобный мусор) или
    '' если невалиден. Срезает схему/путь, если передали URL. Чистая, тест=бой."""
    s = (d or "").strip().rstrip("/")
    if "://" in s:
        s = s.split("://", 1)[1]
    s = s.split("/")[0].lower()
    if not s or len(s) > 253 or "." not in s:
        return ""
    labels = s.split(".")
    for lab in labels:
        if not lab or len(lab) > 63:
            return ""
        if not all(c.isalnum() or c == "-" for c in lab):
            return ""
        if lab[0] == "-" or lab[-1] == "-":
            return ""
    # TLD — буквенный (режем IP и мусор)
    if not labels[-1].isalpha():
        return ""
    return s


def nginx_server_block(domain: str, sub_path: str, web_port: int,
                       *, cert_live_dir: str = "/etc/letsencrypt/live") -> str:
    """server{}-блок мастера для ОДНОГО CDN-домена: TLS по letsencrypt-серту этого
    домена + `location /<SUB_PATH>/` → sihaweb (127.0.0.1:web_port). Всё прочее → 404
    (домен обслуживает ТОЛЬКО подписку). Идентичность — по `server_name=<domain>` (SNI),
    поэтому основной site-config (service.invalid) не трогается. Валидирует аргументы
    (бросает ValueError). Чистая, тест=бой."""
    dom = valid_domain(domain)
    if not dom:
        raise ValueError("невалидный домен")
    sp = (sub_path or "").strip()
    if not (len(sp) == 8 and sp.isalnum() and sp.isascii()):
        raise ValueError("sub_path должен быть РОВНО 8 букв/цифр")
    port = int(web_port)
    if not (1 <= port <= 65535):
        raise ValueError("web_port вне диапазона")
    live = cert_live_dir.rstrip("/")
    return f"""# siha sub-cert (Часть 2) — AUTO issue_sub_cert.sh для {dom}. Не править руками.
server {{
    listen 443 ssl;
    http2 on;
    server_name {dom};

    ssl_certificate     {live}/{dom}/fullchain.pem;
    ssl_certificate_key {live}/{dom}/privkey.pem;

    location /{sp}/ {{
        proxy_pass http://127.0.0.1:{port};
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_pass_request_headers on;
    }}
    location / {{ return 404; }}
}}
"""
