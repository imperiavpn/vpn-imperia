#!/usr/bin/env bash
# VPN Imperia node installation step. Run after schema initialization, before
# starting the new panel. Never discover other panels or load old environment files.
set -euo pipefail

usage() {
  printf '%s\n' 'Usage: bash deploy.sh --configure-3x-ui sqlite /absolute/path/to/new-panel.db' \
                '       bash deploy.sh --configure-3x-ui postgres DATABASE LOCAL_ROLE' >&2
  exit 2
}

[[ $# -ge 3 && $1 == --configure-3x-ui ]] || usage

settings_sql() {
  # 3x-ui indexes settings.key without requiring uniqueness. Update then insert,
  # and roll back if duplicate rows or a collision with the plain path exist.
  cat <<'SQL'
CREATE TEMP TABLE imperia_json_settings ("key" text PRIMARY KEY, "value" text NOT NULL);
INSERT INTO imperia_json_settings VALUES
  ('subEnable','true'),
  ('subJsonEnable','true'),
  ('subJsonAlwaysArray','true'),
  ('subJsonPath','/json/');
UPDATE settings SET "value" = (
  SELECT target."value" FROM imperia_json_settings target WHERE target."key" = settings."key"
) WHERE "key" IN (SELECT "key" FROM imperia_json_settings);
INSERT INTO settings ("key", "value")
  SELECT target."key", target."value" FROM imperia_json_settings target
  WHERE NOT EXISTS (SELECT 1 FROM settings s WHERE s."key" = target."key");
CREATE TEMP TABLE imperia_json_check (valid integer NOT NULL CHECK (valid = 1));
INSERT INTO imperia_json_check SELECT CASE WHEN
  (SELECT count(*) FROM settings JOIN imperia_json_settings USING ("key")) = 4
  AND (SELECT count(DISTINCT "key") FROM settings JOIN imperia_json_settings USING ("key","value")) = 4
  AND NOT EXISTS (SELECT 1 FROM settings WHERE "key" IN ('subPath','subClashPath')
                  AND rtrim(ltrim("value", '/'), '/') = 'json')
  THEN 1 ELSE 0 END;
DROP TABLE imperia_json_check;
DROP TABLE imperia_json_settings;
SQL
}

case "$2" in
  sqlite)
    [[ $# == 3 && $3 == /* && -f $3 && ! -L $3 ]] || usage
    interpreter=python3
    if [[ $OSTYPE == msys* || $OSTYPE == cygwin* ]]; then interpreter=python; fi
    settings_sql | "$interpreter" -I -B -c '
from pathlib import Path
import sqlite3
import sys
path = Path(sys.argv[1]).resolve(strict=True)
db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)
try:
    db.executescript("BEGIN IMMEDIATE;\n" + sys.stdin.read() + "\nCOMMIT;")
finally:
    db.close()
' "$3"
    ;;
  postgres)
    [[ $# == 4 && $3 =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ && $4 =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]] || usage
    {
      echo 'BEGIN; SET LOCAL search_path TO pg_catalog, public;'
      echo "SET LOCAL lock_timeout = '5s'; LOCK TABLE public.settings IN SHARE ROW EXCLUSIVE MODE;"
      settings_sql
      echo 'COMMIT;'
    } | env -i PATH=/usr/bin:/bin psql -X -w -v ON_ERROR_STOP=1 \
        -h /var/run/postgresql -U "$4" -d "$3"
    ;;
  *) usage ;;
esac
printf '%s\n' 'VPN Imperia: verified 3x-ui JSON subscriptions at /json/.'
