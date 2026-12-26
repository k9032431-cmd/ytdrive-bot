"""Настройки из .env рядом с проектом."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


BOT_TOKEN = _str("BOT_TOKEN")
ADMIN_IDS = {int(x) for x in _str("ADMIN_IDS").replace(";", ",").split(",") if x.strip().isdigit()}

# OAuth-клиент Google типа «TVs and Limited Input devices» (вход в Drive по коду)
GOOGLE_CLIENT_ID = _str("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = _str("GOOGLE_CLIENT_SECRET")
DRIVE_FOLDER = _str("DRIVE_FOLDER", "YouTube")

# Качество: не выше этого (фильмы по 2–6 часов — 4K не нужен и не влезет на Drive)
MAX_HEIGHT = int(_str("MAX_HEIGHT", "1080") or 1080)

DATA_DIR = Path(_str("DATA_DIR", str(ROOT / "data")))
DOWNLOAD_DIR = DATA_DIR / "downloads"
# Официальный готовый файл yt-dlp (со своим Python внутри): свежие версии требуют
# Python 3.11+, а на сервере может быть 3.10. Обновляется сам: yt-dlp -U
YTDLP = _str("YTDLP", "/usr/local/bin/yt-dlp")
# Серверные IP YouTube часто не пускает без входа («confirm you're not a bot»), а клиент
# встроенного плеера (web_embedded) при этом работает — пробуем его вместе с обычными
YT_CLIENTS = _str("YT_CLIENTS", "default,web_embedded")

# Адреса — для проверок с поддельным сервером
GOOGLE_OAUTH = _str("GOOGLE_OAUTH", "https://oauth2.googleapis.com")
DRIVE_API = _str("DRIVE_API", "https://www.googleapis.com")
