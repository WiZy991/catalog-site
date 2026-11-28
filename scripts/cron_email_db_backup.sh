#!/usr/bin/env bash
# Еженедельный бэкап БД на почту onesimus25@mail.ru
# Cron (Reg.ru), каждое воскресенье в 03:00:
#   0 3 * * 0 /path/to/site/scripts/cron_email_db_backup.sh
#
# Пример для типичного пути на хостинге:
#   0 3 * * 0 cd /home/USER/onesimus25.ru && ./scripts/cron_email_db_backup.sh

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

mkdir -p logs backups

PYTHON="python"
if [ -x "$ROOT/venv/bin/python" ]; then
  PYTHON="$ROOT/venv/bin/python"
elif [ -x "$ROOT/../venv/bin/python" ]; then
  PYTHON="$ROOT/../venv/bin/python"
fi

"$PYTHON" manage.py email_db_backup >> "$ROOT/logs/db_backup_email.log" 2>&1
