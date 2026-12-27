#!/bin/bash
# .claude/hooks/restore-context.sh
#
# SessionStart, matcher: "compact" — фирит после ЛЮБОЙ компактации, ручной
# или авто. Если save-context.sh (срабатывает только на "auto") успел
# что-то записать — возвращает это в контекст и стирает файл, чтобы при
# следующей ручной компактации не всплыл устаревший хендовер.

handover_file="${CLAUDE_PROJECT_DIR}/.claude/precompact-handover.md"

if [ -s "$handover_file" ]; then
  content=$(cat "$handover_file")
  jq -n --arg ctx "Сохранено перед авто-компактацией (биллинг / схема БД / открытые задачи / несинхронизированные доки — закрой их до пуша):

$content" '{hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: $ctx}}'
  rm -f "$handover_file"
fi

exit 0
