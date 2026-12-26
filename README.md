# YouTube → Google Drive (Telegram-бот)

Пришлите боту ссылку на YouTube — он скачает ролик (до 1080p), положит на ваш Google Drive и ответит ссылкой на файл.

## Установка одной командой

Ubuntu или Debian, под root:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/k9032431-cmd/ytdrive-bot/main/install.sh)
```

Установщик спросит:

1. **Токен бота** — от [@BotFather](https://t.me/BotFather).
2. **Ваш ID в Telegram** — подскажет [@userinfobot](https://t.me/userinfobot).
3. **GOOGLE_CLIENT_ID и GOOGLE_CLIENT_SECRET** — в [Google Cloud Console](https://console.cloud.google.com/): включите Google Drive API, затем Credentials → Create credentials → OAuth client ID → тип **TVs and Limited Input devices**.

После установки откройте бота и отправьте `/drive`, чтобы войти в Google.

**Обновление** — та же команда: настройки и вход в Google сохранятся.

## Команды бота

- `/drive` — подключить Google Drive
- `/status` — место на Drive и очередь
- `/update` — обновить yt-dlp
- `/cookies` — что делать, если YouTube просит войти

Файлы на Drive открываются всем, у кого есть ссылка.

## Если бот не отвечает

```bash
systemctl status ytdrive-bot
journalctl -u ytdrive-bot -n 50
```
