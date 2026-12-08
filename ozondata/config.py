"""Пути, время и настройки программы.

Все данные лежат в одной папке (DATA_DIR):
  shops.json      — магазины и ключи API (в git не попадает, на сервере — в томе /data);
  settings.json   — расписание и прочие настройки из вкладки «Настройки»;
  ozon.db         — база SQLite со всеми таблицами;
  raw/            — сжатые ответы Озона;
  logs/app.log    — журнал с ротацией;
  exports/        — готовые выгрузки.
"""
import json
import os
import threading
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_dotenv(path):
    """Необязательный .env рядом с программой (KEY=VALUE). Уже заданные переменные не перезаписываются."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except OSError:
        pass


_load_dotenv(os.path.join(ROOT, ".env"))

DATA_DIR = os.path.abspath(os.environ.get("OZON_DATA_DIR") or os.path.join(ROOT, "data"))
DB_PATH = os.path.join(DATA_DIR, "ozon.db")
RAW_DIR = os.path.join(DATA_DIR, "raw")
LOG_DIR = os.path.join(DATA_DIR, "logs")
EXPORT_DIR = os.path.join(DATA_DIR, "exports")
SHOPS_PATH = os.path.join(DATA_DIR, "shops.json")
# память для базы: кэш на соединение и окно mmap (по умолчанию — под сервер с 8 ГБ; на слабом можно уменьшить)
DB_CACHE_MB = int(os.environ.get("OZON_DB_CACHE_MB") or 128)
DB_MMAP_MB = int(os.environ.get("OZON_DB_MMAP_MB") or 1024)
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
SERVER_MODE = os.environ.get("OZON_DATA_SERVER") == "1"

SELLER_BASE = os.environ.get("OZON_SELLER_BASE", "https://api-seller.ozon.ru")
PERF_BASE = os.environ.get("OZON_PERF_BASE", "https://api-performance.ozon.ru")

# Москва живёт по UTC+3 без перехода на летнее время — так считает и личный кабинет Озона.
MSK = timezone(timedelta(hours=3), "MSK")


def now_utc():
    return datetime.now(timezone.utc)


def now_msk():
    return datetime.now(MSK)


def iso(dt):
    """Время в ISO с секундами, всегда в UTC: 2026-12-04T15:00:00Z."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_dirs():
    for d in (DATA_DIR, RAW_DIR, LOG_DIR, EXPORT_DIR):
        os.makedirs(d, exist_ok=True)


DEFAULT_SETTINGS = {
    "price_every_hours": 3,       # снимки цен и индекса цен: 0, 3, 6 … 21 ч по Москве
    "daily_at": "06:30",          # всё остальное — раз в день в это время (по Москве)
    "history_days": 14,           # сколько последних дней истории перекачивать каждый день
    "group_by": "created",
    "schemes": ["FBO"],           # какие схемы торговли анализировать: FBO, FBS, rFBS        # автогруппы SKU: created — по дате создания карточки, name — по названию
    "keep_raw_days": 0,           # 0 — хранить сырые ответы всегда
    "paused": False,              # пауза расписания (ручной запуск работает)
}

_lock = threading.Lock()


def write_json(path, data):
    """Запись через временный файл — при сбое питания старый файл остаётся целым."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def settings():
    with _lock:
        s = dict(DEFAULT_SETTINGS)
        s.update(read_json(SETTINGS_PATH, {}))
        return s


def save_settings(new):
    with _lock:
        s = dict(DEFAULT_SETTINGS)
        s.update(read_json(SETTINGS_PATH, {}))
        for k, v in new.items():
            if k in DEFAULT_SETTINGS:
                s[k] = v
        s["price_every_hours"] = max(1, min(24, int(s["price_every_hours"])))
        s["history_days"] = max(1, min(90, int(s["history_days"])))
        sch = [x for x in ("FBO", "FBS", "rFBS") if x in (s.get("schemes") or [])]
        s["schemes"] = sch or ["FBO"]
        if s.get("group_by") not in ("created", "name"):
            s["group_by"] = "created"
        hh, mm = str(s["daily_at"]).split(":")
        s["daily_at"] = "%02d:%02d" % (int(hh) % 24, int(mm) % 60)
        write_json(SETTINGS_PATH, s)
        return s
