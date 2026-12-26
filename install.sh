#!/bin/bash
# Установка бота «YouTube → Google Диск» (Ubuntu / Debian, под root):
#   bash <(curl -fsSL https://raw.githubusercontent.com/k9032431-cmd/ytdrive-bot/main/install.sh)
# Повторный запуск = обновление (настройки и вход в Google сохраняются).
# Без вопросов: заранее задать BOT_TOKEN, ADMIN_IDS, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET.
set -e
APP=${YTD_APP:-/opt/ytdrive}
SVC=${YTD_SVC:-ytdrive-bot}
SRC=${YTD_SRC:-https://codeload.github.com/k9032431-cmd/ytdrive-bot/tar.gz/refs/heads/main}
DENO=2.9.5

say()  { printf '\n\033[1;36m%s\033[0m\n' "$*"; }
fail() { printf '\n\033[1;31mОШИБКА: %s\033[0m\n' "$*" >&2; exit 1; }
trim() { printf '%s' "$1" | tr -d ' \t\r\n'; }
# Вопросы читаем с терминала: так работает и «curl ... | bash»
ask()  {
  local v
  { read -r -p "$1" v < /dev/tty; } 2>/dev/tty || fail "нет терминала для вопросов — задайте настройки переменными"
  trim "$v"
}
bot_name() { curl -s -m 20 "https://api.telegram.org/bot$1/getMe" | grep -o '"username":"[^"]*"' | cut -d'"' -f4; }

settings() {
  TOKEN=$(trim "$BOT_TOKEN"); ADMINS=$(trim "$ADMIN_IDS")
  GID=$(trim "$GOOGLE_CLIENT_ID"); GSECRET=$(trim "$GOOGLE_CLIENT_SECRET")
  if [ -n "$TOKEN" ]; then
    NAME=$(bot_name "$TOKEN")
    [ -n "$NAME" ] || fail "Telegram не принял BOT_TOKEN"
  else
    say "Токен бота (выдаёт @BotFather, вида 123456:ABC...)"
    while :; do
      TOKEN=$(ask "Токен: ")
      NAME=$(bot_name "$TOKEN")
      [ -n "$NAME" ] && { echo "OK, бот @$NAME"; break; }
      echo "Telegram не принял токен, проверьте и вставьте ещё раз."
    done
  fi
  [ -n "$ADMINS" ] || say "Ваш числовой ID в Telegram (узнать: @userinfobot). Несколько — через запятую"
  until printf '%s' "$ADMINS" | grep -Eq '^[0-9]+(,[0-9]+)*$'; do
    [ -z "$ADMINS" ] || echo "Нужны только цифры, например 123456789"
    ADMINS=$(ask "ID: ")
  done
  if [ -z "$GID" ] || [ -z "$GSECRET" ]; then
    say "OAuth-клиент Google типа «TVs and Limited Input devices» (как получить — в README)"
    while [ -z "$GID" ]; do GID=$(ask "GOOGLE_CLIENT_ID: "); done
    while [ -z "$GSECRET" ]; do GSECRET=$(ask "GOOGLE_CLIENT_SECRET: "); done
  fi
}

main() {
  [ "$(id -u)" = 0 ] || fail "запускайте под root"
  command -v apt-get >/dev/null || fail "нужен сервер с Ubuntu или Debian"
  export DEBIAN_FRONTEND=noninteractive
  command -v curl >/dev/null || { apt-get update -qq && apt-get install -y -qq curl >/dev/null; }

  if [ -f "$APP/.env" ] && grep -q '^BOT_TOKEN=.' "$APP/.env"; then
    say "Бот уже стоит — обновляю, настройки оставляю прежние."
    FRESH=0
  else
    FRESH=1
    settings
  fi

  say "Скачиваю бота…"
  TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
  curl -fsSL --retry 3 -o "$TMP/src.tgz" "$SRC" || fail "не удалось скачать бота с GitHub"
  mkdir "$TMP/src"
  tar -xzf "$TMP/src.tgz" -C "$TMP/src" --strip-components=1 --no-same-owner --no-same-permissions
  [ -f "$TMP/src/ytdrive/__main__.py" ] || fail "архив с GitHub неполный"

  say "Ставлю программы (несколько минут)…"
  need=""
  python3 -c 'import ensurepip' 2>/dev/null || need="$need python3-venv"
  command -v ffmpeg >/dev/null || need="$need ffmpeg"
  command -v unzip  >/dev/null || need="$need unzip"
  [ -z "$need" ] || { apt-get update -qq && apt-get install -y -qq $need >/dev/null; }
  case "$(uname -m)" in
    aarch64|arm64) DENO_ARCH="aarch64-unknown-linux-gnu"; YTDLP_BIN="yt-dlp_linux_aarch64" ;;
    *)             DENO_ARCH="x86_64-unknown-linux-gnu";  YTDLP_BIN="yt-dlp_linux" ;;
  esac
  if ! /usr/local/bin/deno --version >/dev/null 2>&1; then
    curl -fsSL -o "$TMP/deno.zip" "https://github.com/denoland/deno/releases/download/v$DENO/deno-$DENO_ARCH.zip"
    unzip -o -q "$TMP/deno.zip" -d /usr/local/bin && chmod 755 /usr/local/bin/deno
  fi
  if ! /usr/local/bin/yt-dlp --version >/dev/null 2>&1; then
    curl -fsSL -o /usr/local/bin/yt-dlp "https://github.com/yt-dlp/yt-dlp/releases/latest/download/$YTDLP_BIN"
    chmod 755 /usr/local/bin/yt-dlp
  fi
  /usr/local/bin/yt-dlp -U >/dev/null 2>&1 || true

  mkdir -p "$APP/data" && chmod 700 "$APP/data"
  if [ "$FRESH" = 1 ]; then
    ( umask 077; printf 'BOT_TOKEN=%s\nADMIN_IDS=%s\nGOOGLE_CLIENT_ID=%s\nGOOGLE_CLIENT_SECRET=%s\n' \
        "$TOKEN" "$ADMINS" "$GID" "$GSECRET" > "$APP/.env" )
  fi
  chmod 600 "$APP/.env"
  [ -x "$APP/env/bin/python" ] || python3 -m venv "$APP/env"
  "$APP/env/bin/pip" -q --disable-pip-version-check install -U -r "$TMP/src/requirements.txt"
  # Старый код меняем только теперь, когда всё остальное уже получилось
  rm -rf "$APP/ytdrive"
  cp -r "$TMP/src/ytdrive" "$TMP/src/requirements.txt" "$APP/"

  sed "s#/opt/ytdrive#$APP#g" "$TMP/src/deploy/ytdrive-bot.service" > "/etc/systemd/system/$SVC.service"
  systemctl daemon-reload
  if [ -n "$YTD_NOSTART" ]; then say "Проверка: запуск пропущен"; return; fi
  systemctl enable -q "$SVC"
  systemctl restart "$SVC"
  sleep 6
  if ! systemctl is-active -q "$SVC"; then
    journalctl -u "$SVC" -n 15 --no-pager -o cat
    fail "бот не запустился — пришлите скрин этого экрана"
  fi
  say "ГОТОВО! Бот работает."
  [ "$FRESH" = 0 ] || echo "Откройте бота @$NAME, нажмите Start и отправьте /drive — войдите в Google по коду."
}

main
