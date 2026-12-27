# Фаервол-харденинг флота (ufw)

Цель: снаружи нода выглядит как обычный HTTPS-сайт — открыты только 80/443 +
собственные каналы VPN + SSH; лишние админ/бэкенд-порты закрыты. Механизм ufw:
`default deny incoming` + **удаление лишних `allow`** (порт закрывается сам,
явные `deny` не нужны). Прод — по одной ноде, SSH-правило первым, вторая
сессия открыта.

## KEEP-набор по ролям
| Роль | Открыто наружу |
|---|---|
| **bridge (origin)** | `SSH`, `80/tcp`, `443/tcp` — и всё |
| **exit single-IP** | + `443/udp` (Hysteria), `8443/tcp` (Reality), `20000:30000/udp` (хоппинг) |
| **exit multi-IP** | + `443/udp`; Reality на своём `IP:443` (покрыт `443/tcp`); `20000:30000/udp` |
| **Vision-exit** | + `10443/tcp from <ORIGIN_IP>` (fast-путь, см. `09-…`) |
| любой, если 3proxy | `8888/tcp` — **только** `from <whitelist-IP>`, не миру |

Закрываем везде: `2053` (gRPC за nginx), `2083/2096` (панель/подписка за nginx),
`1443` (Hysteria-4G, если нет инбаунда), `5201` (iperf3) и прочий дрейф.

## Порядок на ноду (безопасно, без lockout)
1. Открыть **вторую SSH-сессию**; подтвердить порт sshd: `ss -tlnp | grep sshd`.
2. `ufw limit <SSH>/tcp` — **SSH первым** (до `enable`; если старое SSH-правило
   другое — сперва добавить новое, потом трогать старое).
3. `ufw delete allow <лишний>` по спецификации (не по номеру — номера сдвигаются).
4. Панель торчит на 2083? Сперва **спрятать за nginx**
   (`isolate_panel_behind_nginx`, порядок в `09-…` §Amsterdam), проверить
   `https://<домен>/<secret>/`, и **только потом** `ufw delete allow 2083/tcp`.
5. `ufw status verbose` = только KEEP; SSH из свежей сессии; каналы + провижн живы.

Откат любого правила — `ufw allow …` обратно (дёшево).

## Грабли (проверено на флоте)
- **⚠️ `apt install ufw` сносит `iptables-persistent` / `netfilter-persistent`.**
  Если порт-хоппинг Hysteria держался на них (NAT `REDIRECT --dport 20000:30000
  → 443`), после установки ufw он **пропадёт на reboot**. Лечение: держать
  REDIRECT в **`ufw before.rules`** (`*nat`-блок) — ufw грузит его на буте.
  Проверка persistence без ребута: `systemctl is-enabled ufw` = `enabled` +
  `sed -n '/\*nat/,/COMMIT/p' /etc/ufw/before.rules`.
- **Панель (2083) наружу не нужна** — билинг ходит в 3x-ui по **443-пути**
  (`_base_url = scheme://host:port/base_path`, `port=443`, `base_path=<secret>`).
  `2096` (подписка 3x-ui) билинг **не использует** (берёт ссылки через
  `/panel/api/clients/links/{email}` на 443; юзерам отдаёт свою `/sub`).
- **Reality:** single-IP → на `8443/tcp`; multi-IP → на своём `IP:443` (покрыт
  `443/tcp`, `8443` можно закрыть, если Reality уже на IP:443).
- **Направление ната в INPUT:** ufw фильтрует ПОСЛЕ nat-PREROUTING. Для Vision
  DNAT `443→10443` INPUT видит `10443` → нужен `allow 10443 from <origin>`
  (пост-DNAT). Для хоппинга наоборот: REDIRECT `20000:30000→443` до INPUT →
  `443/udp` уже покрывает (доп. `allow 20000:30000/udp` — как в `deploy.sh`,
  безвредно).
- **3proxy `8888`** — только `from <whitelist-IP>`, не открывать миру.
- **Масккировочные хоп-порты** (напр. `500/3478/4500`, `19300:19302` → 443,
  под IPSec/STUN/Meet) — нестандарт (в `deploy.sh` их нет, в клиентских ссылках
  билинга их нет). Держать только если осознанно нужно под ТСПУ.

## Итоговый флот (2026-09, эталон)
| Нода | Роль | Наружу |
|---|---|---|
| origin (VDSina-ru) | bridge | SSH, 80, 443/tcp |
| USA-Silicon | exit 1-IP | + 443/udp, 8443, 20000:30000/udp |
| P2G-Netherlands | exit 3-IP, Vision | + 443/udp, 20000:30000/udp, 8888(wl), 10443(from origin) |
| Amsterdam | exit 1-IP | + 443/udp, 8443, 8888(wl); панель спрятана за nginx |
| Riga | exit | + 443/udp, 20000:30000/udp, 8888(wl); ufw поставлен с нуля |
