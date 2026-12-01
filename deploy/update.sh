#!/usr/bin/env bash
# Запуск от root: bash /opt/zachetka/src/deploy/update.sh
set -euo pipefail
umask 077
export LC_ALL=C

APP=/opt/zachetka
SERVICE=zachetka
SRC=$APP/src
DATA=$APP/pb_data
BACKUPS=/var/backups/zachetka-updates
HEALTH=http://127.0.0.1:8090/api/health
KEEP=5

fail() { printf 'Ошибка: %s\n' "$*" >&2; exit 1; }
as_app() { runuser -u "$SERVICE" -- "$@"; }
repo() { as_app git -C "$SRC" "$@"; }

wait_for_health() {
  local attempt
  for ((attempt=0; attempt<30; attempt++)); do
    if systemctl is-active --quiet "$SERVICE" &&
      curl --noproxy '*' -fsS --max-time 1 -o /dev/null "$HEALTH" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}

check_space() {
  local kib entries need_backup need_stage free_backup free_stage
  # Несжатый объём с запасом на заголовки архива, блоки файлов и миграции.
  kib=$(du -sk --apparent-size --exclude="$DATA/backups" "$DATA" | cut -f1)
  entries=$(find "$DATA" -path "$DATA/backups" -prune -o -printf '.\n' | wc -l)
  need_backup=$((kib + 2 * entries + 64 * 1024))
  need_stage=$((kib + 8 * entries + 128 * 1024))
  free_backup=$(df -Pk "$BACKUPS" | awk 'NR==2 {print $4}')
  free_stage=$(df -Pk "$APP" | awk 'NR==2 {print $4}')
  if [[ $(stat -c %d "$BACKUPS") == "$(stat -c %d "$APP")" ]]; then
    ((free_backup >= need_backup + need_stage)) ||
      fail "мало свободного места для архива и копии для миграций (нужно $((need_backup + need_stage)) КиБ)."
  else
    ((free_backup >= need_backup && free_stage >= need_stage)) ||
      fail "мало свободного места для архива или копии для миграций."
  fi
}

rotate_backups() {
  local folder i
  local -a archives=()
  for folder in "$BACKUPS"/update-*; do
    [[ ${folder##*/} =~ ^update-[0-9]{8}T[0-9]{6}Z-[a-zA-Z0-9]{8}$ &&
       -f "$folder/data.tar.gz" && -f "$folder/revision" ]] && archives+=("$folder")
  done
  for ((i=0; i<${#archives[@]} - KEEP; i++)); do
    rm -rf -- "${archives[i]}" || printf 'Не удалось удалить старую копию %s\n' "${archives[i]}" >&2
  done
}

recover() {
  if ((starting_new)); then
    systemctl stop "$SERVICE" || return 1
  fi
  if [[ -d "$stage/previous" ]]; then
    if [[ -d "$DATA" ]]; then
      if [[ -e "$DATA/backups" && ! -e "$stage/previous/backups" ]]; then
        mv -T -- "$DATA/backups" "$stage/previous/backups" || return 1
      fi
      mv -T -- "$DATA" "$stage/failed" || return 1
    fi
    mv -T -- "$stage/previous" "$DATA" || return 1
  fi
  if ((switching_code)); then
    repo reset --keep "$previous" || return 1
  fi
  systemctl start "$SERVICE" && wait_for_health
}

cleanup() {
  local status=$?
  trap - EXIT
  trap '' HUP INT TERM
  if ((status != 0 && stopped)); then
    echo "Обновление прервано. Возвращаю прежнюю версию приложения и данные."
    if recover; then
      echo "Прежняя версия приложения снова работает."
      rm -f -- "$marker"
      if [[ -d "$stage/failed" ]]; then
        echo "Данные неудачного запуска сохранены в $stage/failed."
        stage=""
      fi
    else
      journalctl -u "$SERVICE" -n 30 --no-pager || true
      echo "Автоматическое восстановление не завершилось. Сведения для восстановления: $marker" >&2
      exit "$status"
    fi
  fi
  if [[ -n "$pending" ]]; then rm -rf -- "$pending" || true; fi
  if [[ -n "$stage" ]]; then rm -rf -- "$stage" || true; fi
  if [[ -n "$archive" && -d "$archive" ]]; then rotate_backups; fi
  exit "$status"
}

[[ $(id -u) == 0 ]] || fail "запустите от имени root."
[[ -d "$DATA" && ! -L "$DATA" ]] || fail "каталог данных $DATA недоступен."
[[ $(stat -c %d "$DATA") == "$(stat -c %d "$APP")" ]] || fail "каталог данных должен находиться на том же диске, что и $APP."
[[ ! -L "$BACKUPS" ]] || fail "каталог копий не должен быть ссылкой."
install -d -m 0700 -- "$BACKUPS"
exec 9>"$BACKUPS/update.lock"
flock -n 9 || fail "другое обновление уже выполняется."
marker=$BACKUPS/in-progress
[[ ! -e "$marker" ]] || fail "предыдущее обновление не завершилось. Проверьте $marker и инструкцию по восстановлению."

[[ $(repo symbolic-ref --quiet --short HEAD) == main ]] || fail "на сервере должна быть выбрана ветка main."
changes=$(repo status --porcelain --untracked-files=normal)
[[ -z "$changes" ]] || fail "в каталоге кода есть локальные изменения."
previous=$(repo rev-parse HEAD)
repo fetch --no-tags origin refs/heads/main
target=$(repo rev-parse FETCH_HEAD)
if [[ "$previous" == "$target" ]]; then
  echo "Установлена последняя версия."
  exit 0
fi
repo merge-base --is-ancestor "$previous" "$target" || fail "обновление невозможно без переписывания истории."
check_space

pending=""
archive=""
stage=""
stopped=0
switching_code=0
starting_new=0
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

pending=$(mktemp -d "$BACKUPS/.incoming.XXXXXXXX")
stamp=$(date -u +%Y%m%dT%H%M%SZ)
archive=$BACKUPS/update-$stamp-${pending##*.}
stage=$(mktemp -d "$APP/.update-data.XXXXXXXX")
chgrp "$SERVICE" "$stage"
chmod 0750 "$stage"

printf 'previous=%s\ntarget=%s\narchive=%s\nstage=%s\n' "$previous" "$target" "$archive" "$stage" > "$marker"
stopped=1
systemctl stop "$SERVICE"

echo "Сохраняю базу и вложения…"
check_space
[[ -s "$DATA/data.db" && -s "$DATA/auxiliary.db" ]] || fail "не найдены обе базы PocketBase."
printf '%s\n' "$previous" > "$pending/revision"
as_app "$APP/pocketbase" --version > "$pending/pocketbase-version"
tar --exclude=pb_data/backups -czf "$pending/data.tar.gz" -C "$APP" pb_data
gzip -t "$pending/data.tar.gz"
tar -dzf "$pending/data.tar.gz" -C "$APP"
tar -xzf "$pending/data.tar.gz" -C "$stage"
mv -T -- "$pending" "$archive"
pending=""
sync -f "$BACKUPS"
echo "Копия проверена: $archive"

echo "Проверяю миграции на отдельной копии данных…"
switching_code=1
repo merge --ff-only "$target"
as_app "$APP/pocketbase" migrate up --dir "$stage/pb_data" \
  --publicDir "$SRC/pb_public" --hooksDir "$SRC/pb_hooks" --migrationsDir "$SRC/pb_migrations"

# Исходная база остаётся под рукой до успешного запуска.
mv -T -- "$DATA" "$stage/previous"
mv -T -- "$stage/pb_data" "$DATA"
if [[ -e "$stage/previous/backups" ]]; then
  mv -T -- "$stage/previous/backups" "$DATA/backups"
fi

starting_new=1
systemctl start "$SERVICE"
if ! wait_for_health; then
  journalctl -u "$SERVICE" -n 30 --no-pager || true
  fail "новая версия не прошла проверку запуска."
fi

rm -f -- "$marker"
stopped=0
echo "Готово: приложение обновлено и работает."
