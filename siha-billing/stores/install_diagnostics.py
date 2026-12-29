"""Closed vocabulary for untrusted node reports. Never persist shell text or API output."""
import hashlib
import re

# Safe phase names and local troubleshooting instructions for unexpected exits.
PHASES = {
    "bootstrap": ("Bootstrap", "Проверьте доступность раздачи и целостность архива."),
    "download": ("Загрузка тарбола", "curl — проверьте доступ к HTTPS-раздаче мастера."),
    "checksum": ("Проверка SHA256", "sha256sum — проверьте публикацию и целостность файлов."),
    "unpack": ("Распаковка", "tar — проверьте архив, права и свободное место."),
    "preset": ("Пресет мастера", "Проверьте доступ к API установки и настройки пресета."),
    "init": ("Подготовка системы", "Проверьте пакеты, свободное место и доступ к репозиториям."),
    "ssh": ("Настройка SSH", "Проверьте sshd -t, sshd -T и systemctl status ssh."),
    "network": ("Стабилизация сети", "Проверьте вывод net-stabilize.sh и состояние шлюза."),
    "bek": ("Подготовка BACK", "Проверьте агент, ключ egress и доступ к мастеру."),
    "egress": ("Привязка BACK", "Проверьте связь EXIT с бэком и доступ мастера к EXIT."),
    "deploy": ("Параметры установки", "Проверьте параметры deploy.sh и выбранную роль."),
    "ufw": ("Настройка UFW", "Проверьте ufw status и прослушиваемый SSH-порт."),
    "dns": ("Настройка DNS", "Проверьте зоны Cloudflare, права токена и A-запись ноды."),
    "ssl": ("Сертификат TLS", "Проверьте acme.sh, DNS, HTTP-01 и nginx -t."),
    "nginx": ("Настройка nginx", "Проверьте nginx -t и systemctl status nginx."),
    "panel": ("Панель 3x-ui", "Проверьте systemctl status x-ui и сертификат панели."),
    "proxy": ("Установка 3proxy", "Проверьте systemctl status 3proxy imperia-proxy-tls."),
    "templates": ("Шаблоны и инбаунды", "Проверьте API 3x-ui, шаблоны и занятые порты."),
    "enroll": ("Регистрация EXIT", "Проверьте доступ к enroll-exit, токен и выбранную карточку."),
    "agent": ("Ключ агента", "Проверьте install-backend-key.sh и SSH-доступ мастера."),
    "packages": ("Пакеты системы", "Проверьте apt и доступ к репозиториям."),
    "sysctl": ("Параметры ядра", "Проверьте вывод sysctl."),
    "fail2ban": ("Настройка fail2ban", "Проверьте systemctl status fail2ban."),
    "xray": ("Настройка Xray", "Проверьте systemctl status xray."),
}
INFO = {
    "attached": "Бэк прикреплён к карточке EXIT.",
    "live": "Egress поднят.",
    "stabilized": "net-stabilize.sh завершён.",
    "role": "Выбрана роль ноды.",
    "empty": "Нет включённых шаблонов.",
}
REASONS = {
    "aborted": "Установщик аварийно завершился.",
    "cancel": "Установка отменена пользователем.",
    "signal": "Установщик прерван сигналом.",
    "proxy_creds": "Не удалось получить или проверить учётные данные 3proxy.",
    "proxy_presets": "Проверьте пресет 3proxy и поддержку systemd-creds.",
    "panel_sub": "Не применены настройки подписки 3x-ui.",
    "panel_version": "Версия установщика 3x-ui изменилась. Требуется ручной выбор SSL.",
    "nginx_down": "nginx не запустился перед HTTP-01.",
    "ufw_ssh": "SSH-порт не слушается. Применение правил UFW остановлено.",
    "dns_zone": "Не удалось получить зоны Cloudflare.",
    "dns_domain": "Имя домена не прошло проверку.",
    "email": "Email для выпуска сертификата не прошёл проверку.",
    "transport": "Неизвестный транспорт, выбран Reality.",
    "fail2ban_status": "fail2ban-client status не отработал.",
    "delivery": "Мастер не подтвердил запись этапа в журнал.",
    "partial": "Шаг выполнен не полностью.",
    "ssh_confirm": "Вход на новом SSH-порту не подтверждён.",
    "ssh_config": "Проверка конфигурации SSH не прошла.",
    "ssh_key": "Не найден ключ администратора для входа.",
    "ssh_restart": "Не удалось перезапустить SSH или подтвердить прослушивание порта.",
    "ssh_password": "Отключение входа по паролю не подтверждено.",
    "ssh_restore": "Возвращены предыдущие настройки SSH.",
    "ssh_port": "Порт sshd расходится с настройками UFW.",
    "ssh_include": "В конфигурации SSH отсутствовал Include для drop-in.",
    "ssh_override": "Обнаружена конкурирующая настройка PasswordAuthentication.",
    "key": "Не удалось получить или установить ключ egress. Проверьте /api/node/egress-pubkey.",
    "deps": "Не удалось установить curl или jq.",
    "attach": "Не удалось прикрепить бэк через enroll-bek. Проверьте карточку EXIT.",
    "selection": "Карточка не выбрана. Привязка отменена.",
    "egress_exit": "Бэк прикреплён, egress НЕ поднялся на EXIT.",
    "egress_back": "Бэк прикреплён, egress НЕ поднялся на BACK.",
    "egress_unknown": "Подъём egress не подтверждён.",
    "dry": "Egress в DRY-RUN, туннель не поднят. Проверьте EGRESS_BACK_ENABLED.",
    "skipped": "Egress пропущен. Проверьте NODE_SSH_ENABLED.",
    "stabilize": "Ошибка net-stabilize.sh.",
    "gateway": "Не удалось определить или закрепить шлюз и MAC.",
    "nginx_check": "Проверка nginx не прошла или отсутствует нужная локация. Проверьте nginx -t.",
    "logrotate": "Не удалось включить logrotate.timer. Проверьте systemctl status logrotate.timer.",
    "snap": "Сбой при очистке snapd.",
    "dns_retry": "Мастер отклонил запрос DNS или недоступен.",
    "dns_mismatch": "Публичный IP, интерфейс или DNS не совпадают.",
    "acme": "acme.sh не смог выпустить сертификат.",
    "cert": "Сертификат отсутствует или не соответствует домену.",
    "proxy_down": "Служба 3proxy или TLS-обёртка не запустилась.",
    "proxy_build": "Сборка 3proxy не завершена.",
    "panel_login": "Учётные данные панели не найдены. Регистрация только с API.",
    "panel_tls": "Проверка HTTPS или изоляция панели не завершена.",
    "tpl_skip": "Шаблоны пропущены при выборе.",
    "tpl_invalid": "Шаблон пропущен из-за некорректного JSON.",
    "tpl_exists": "Инбаунд уже применён, повторное создание пропущено.",
    "tpl_port": "Порт занят, инбаунд пропущен.",
    "tpl_list": "Не удалось получить список существующих инбаундов.",
    "tpl_api": "API 3x-ui не подтвердил создание инбаунда.",
    "tpl_restart": "Не удалось перезапустить x-ui после создания инбаундов.",
    "tpl_failed": "apply-templates.sh не завершил применение шаблонов.",
    "enroll_failed": "Не удалось зарегистрировать ноду автоматически.",
    "hopping": "Настройка port hopping не завершена.",
    "upgrade": "apt upgrade завершился с ошибкой.",
    "update": "apt update завершился с ошибкой.",
    "agent_key": "Не удалось установить ключ агента мастера.",
    "finish": "Не удалось подтвердить закрытие сессии.",
}


async def record(conn, key, role, data):
    phase, reason, uid = (data.get(k) for k in ("phase", "reason", "uid"))
    level = data.get("level")
    if (not all(isinstance(v, str) for v in (phase, reason, uid))
            or not re.fullmatch(r"[a-f0-9]{32}", uid) or phase not in PHASES
            or level not in ("info", "warning", "error")
            or reason not in (INFO if level == "info" else REASONS)):
        raise ValueError
    _, hint = PHASES[phase]
    parts = [(INFO if level == "info" else REASONS)[reason]]
    if reason in ("egress_exit", "egress_back", "egress_unknown"):
        parts.append("setup-egress.sh" if data.get("setup") is True else "egress")
        hint = "Проверьте systemctl status imperia-master-routes.service и journalctl -u imperia-master-routes.service на EXIT."
    command = data.get("command")
    if command in ("curl","jq","openssl","sshd","nginx","systemctl","ufw","apt-get","git","make",
                   "install","cp","sed","python3","acme.sh","bash","ip","sysctl","tar"):
        parts.append(command)
    for field, prefix, maximum in (("rc","rc=",255), ("line","строка ",99999),
                                   ("template","шаблон #",2147483647), ("http","HTTP ",599)):
        value = data.get(field)
        if value is not None:
            if type(value) is not int or not 0 <= value <= maximum:
                raise ValueError
            parts.append(prefix + str(value))
    if level != "info":
        parts.append(hint)
    uid = hashlib.sha256(uid.encode("ascii")).hexdigest()[:32]
    async with conn.transaction():
        if not await conn.fetchval("""SELECT id FROM node_install WHERE id=$1 AND NOT finished
                AND NOT journal_cleared AND expires>now() FOR UPDATE""", key):
            raise PermissionError
        if level != "error" and await conn.fetchval(
                "SELECT count(*) FROM node_install_stage WHERE install_id=$1", key) >= 512:
            raise ValueError
        inserted = await conn.fetchval("""INSERT INTO node_install_stage(install_id,stage,role,level,details)
            VALUES($1,$2,$3,$4,$5) ON CONFLICT DO NOTHING RETURNING true""",
            key, f"diag:{phase}:{uid}", role or None, level, " · ".join(parts))
        # Close only fatal attempts. A failed install must never qualify as a finished proxy node.
        if inserted and level == "error":
            await conn.execute("UPDATE node_install SET expires=now() WHERE id=$1", key)
    return {"ok": True}
