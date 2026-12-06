import os
from datetime import datetime
from zoneinfo import ZoneInfo


def load_env(path=".env"):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as env_file:
        for line in env_file:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def as_hour(name, default_hour):
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        hour, minute = default_hour, 0
    else:
        text = str(raw).strip()
        if ":" in text:
            hour_text, minute_text = text.split(":", 1)
            hour, minute = int(hour_text), int(minute_text)
        else:
            hour, minute = int(text), 0
    return f"{hour:02d}:{minute:02d}"


load_env()

def admin_ids_from_env():
    raw = os.getenv("ADMIN_ID", "193350887,6667918449")
    ids = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            number = int(part)
            if number and number not in ids:
                ids.append(number)
    if not ids:
        ids = [193350887]
    if ids == [193350887]:
        ids.append(6667918449)
    return tuple(ids)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = admin_ids_from_env()
ADMIN_ID = ADMIN_IDS[0]
WORK_START = as_hour("WORK_START", 9)
WORK_END = as_hour("WORK_END", 21)
DB_PATH = os.getenv("DB_PATH", "booking.db")
TIMEZONE = os.getenv("TIMEZONE", "Europe/Moscow")


def now_local():
    # Время записи хранится без часового пояса, поэтому берём московские часы, а не часы сервера.
    return datetime.now(ZoneInfo(TIMEZONE)).replace(tzinfo=None)
