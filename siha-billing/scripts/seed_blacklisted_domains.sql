-- REG-049 seed: 20 самых популярных temp-mail доменов.
--
-- Второй уровень (pip-пакет disposable-email-domains) их и так покрывает,
-- но этот seed:
--   • даёт явный контроль — виден в админке → Антифрод, с датой добавления
--     и причиной, можно быстро вручную убрать домен если нужно;
--   • страхует случай когда pip-пакет не установлен или устарел
--     (первый уровень отработает без него);
--   • служит baseline'ом — Мухаммад/будущие админы могут добавить или
--     удалить домен, не разбираясь заново, что «дефолтно».
--
-- Идемпотентно: ON CONFLICT DO NOTHING. Можно запускать многократно.
--
-- Запуск:
--   sudo -u postgres psql -d sihavpn -f scripts/seed_blacklisted_domains.sql
--
-- Проверка после запуска:
--   sudo -u postgres psql -d sihavpn -c \
--     "SELECT COUNT(*) FROM blacklisted_domains WHERE reason LIKE 'seed:%';"

INSERT INTO blacklisted_domains (domain, reason) VALUES
    ('mailinator.com',     'seed: top-1 публичный temp-mail'),
    ('tempmail.com',       'seed: temp-mail.com портал'),
    ('temp-mail.org',      'seed: temp-mail.org портал'),
    ('temp-mail.io',       'seed: temp-mail.io портал'),
    ('tempmail.io',        'seed: tempmail.io alias'),
    ('guerrillamail.com',  'seed: Guerrilla Mail'),
    ('sharklasers.com',    'seed: Guerrilla Mail alias'),
    ('grr.la',             'seed: Guerrilla Mail alias'),
    ('yopmail.com',        'seed: YOPmail (RU популярен)'),
    ('10minutemail.com',   'seed: 10 Minute Mail'),
    ('10minutemail.net',   'seed: 10 Minute Mail alias'),
    ('throwawaymail.com',  'seed: Throwaway Mail'),
    ('throwawayemail.com', 'seed: Throwaway Mail alias'),
    ('dispostable.com',    'seed: Dispostable'),
    ('fakeinbox.com',      'seed: FakeInbox'),
    ('maildrop.cc',        'seed: MailDrop'),
    ('getnada.com',        'seed: Nada Mail'),
    ('mytemp.email',       'seed: MyTemp Email'),
    ('mohmal.com',         'seed: Mohmal (AR)'),
    ('trashmail.com',      'seed: TrashMail')
ON CONFLICT (domain) DO NOTHING;

-- Мини-репорт для админа
SELECT COUNT(*) AS total_domains,
       COUNT(*) FILTER (WHERE reason LIKE 'seed:%') AS from_seed
  FROM blacklisted_domains;
