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
DB_CACHE_MB = int(os.environ.get("OZON_DB_CACHE_MB") or 8)
DB_MMAP_MB = int(os.environ.get("OZON_DB_MMAP_MB") or 0)
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
SERVER_MODE = os.environ.get("OZON_DATA_SERVER") == "1"
# Новые партии из «Характеристик Ozon» (1.23.0): их файл «артикул / ID товара → группа», только чтение.
# На сервере папка данных «Характеристик» подключена к контейнеру как /characteristics (server/compose.yml).
CHARS_GROUPS = os.environ.get("OZON_CHARS_GROUPS") or "/characteristics/stat_groups.json"

SELLER_BASE = os.environ.get("OZON_SELLER_BASE", "https://api-seller.ozon.ru")
PERF_BASE = os.environ.get("OZON_PERF_BASE", "https://api-performance.ozon.ru")
# открытая карточка товара WB (неофициальный адрес — меняется; при 404 сборщик пробует WB_CARD_FALLBACK)
WB_CARD_URL = os.environ.get("OZON_WB_CARD_URL", "https://card.wb.ru/cards/v4/detail")
WB_CARD_FALLBACK = os.environ.get("OZON_WB_CARD_FALLBACK", "https://card.wb.ru/cards/v2/detail")
WB_DEST = os.environ.get("OZON_WB_DEST", "-1257786")     # регион выдачи (Москва) — от него зависят цена и остаток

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
    "price_every_hours": 1,       # снимки цен и индекса цен: каждый N-й час по Москве
    "refresh_every_hours": 1,     # всё остальное (кроме цен конкурентов) — тоже каждые N часов; 0 — только раз в день
    "daily_at": "06:30",          # полный ежедневный сбор в это время (по Москве)
    "history_days": 14,           # сколько последних дней истории перекачивать каждый день
    "group_by": "created",
    "schemes": ["FBO"],           # какие схемы торговли анализировать: FBO, FBS (rFBS программа не учитывает)        # автогруппы SKU: created — по дате создания карточки, name — по названию
    "keep_raw_days": 0,           # 0 — хранить сырые ответы всегда
    "paused": False,              # пауза расписания (ручной запуск работает)
    # журнал событий и скидка Озона
    "event_windows_hours": [12, 24],  # окна «до/после» события, часов (до — те же часы суток раньше)
    "event_price_pct": 3,         # изменение цены продавца, %, которое считается событием
    "event_buyer_pct": 5,         # изменение цены для покупателя, %
    "stock_low_days": 7,          # «мало остатка»: хватит меньше чем на столько дней продаж
    "promo_drop_pct": 20,         # старт партии: первый день, когда цена на столько % ниже первой продажи
    "event_competitor_pct": 5,    # медиана цен конкурентов группы на WB изменилась к прошлому дню, %
    "launch_dates": {},           # старт партии вручную: {"M1|группа": "ГГГГ-ММ-ДД"}
    # уведомления о резком росте расхода на рекламу (adalert.py)
    "ads_alert_on": True,
    "ads_alert_factor": 1.8,      # расход за день ≥ обычного × столько
    "ads_alert_min_rub": 20000,   # и больше обычного хотя бы на столько ₽
    "ads_alert_days": 7,          # обычный день — медиана за столько предыдущих дней
    "start_rule": "action",       # день 0 партии: action — по акции Озона, потом по снижению цены; drop; first_sale
}

_lock = threading.Lock()


def write_json(path, data):
    """Запись через временный файл — при сбое питания старый файл остаётся целым."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())   # свой файл у каждого потока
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


def clean_schemes(v):
    """Схемы, которые программа учитывает: FBO и FBS. rFBS (из старых настроек) отбрасывается."""
    return [x for x in ("FBO", "FBS") if x in (v or [])] or ["FBO"]


def _saved_settings():
    s = dict(DEFAULT_SETTINGS)
    saved = read_json(SETTINGS_PATH, {})
    s.update(saved)
    if saved and "refresh_every_hours" not in saved:     # настройки до 2.9.0: прежние «каждые 3 часа» → каждый час
        s["price_every_hours"] = DEFAULT_SETTINGS["price_every_hours"]
    return s


def settings():
    with _lock:
        s = _saved_settings()
        s["schemes"] = clean_schemes(s.get("schemes"))
        return s


def save_settings(new):
    with _lock:
        s = _saved_settings()
        for k, v in new.items():
            if k in DEFAULT_SETTINGS:
                s[k] = v
        s["price_every_hours"] = max(1, min(24, int(s["price_every_hours"])))
        s["refresh_every_hours"] = max(0, min(24, int(s["refresh_every_hours"])))
        s["history_days"] = max(1, min(90, int(s["history_days"])))
        s["schemes"] = clean_schemes(s.get("schemes"))
        if s.get("group_by") not in ("created", "name"):
            s["group_by"] = "created"
        hrs = s.get("event_windows_hours")
        if isinstance(hrs, str):
            hrs = hrs.replace(";", ",").split(",")
        hrs = sorted({max(1, min(168, int(float(h)))) for h in (hrs or []) if str(h).strip()})
        s["event_windows_hours"] = hrs or [12, 24]
        for k, lo, hi in (("event_price_pct", 0.5, 90), ("event_buyer_pct", 0.5, 90),
                          ("stock_low_days", 1, 90), ("promo_drop_pct", 1, 90), ("event_competitor_pct", 0.5, 90)):
            s[k] = max(lo, min(hi, float(s.get(k) or DEFAULT_SETTINGS[k])))
        s["ads_alert_on"] = bool(s.get("ads_alert_on"))
        for k, lo, hi in (("ads_alert_factor", 1.1, 20), ("ads_alert_min_rub", 0, 10 ** 7), ("ads_alert_days", 3, 30)):
            try:
                v = float(s.get(k))
            except (TypeError, ValueError):
                v = DEFAULT_SETTINGS[k]
            s[k] = max(lo, min(hi, v))
        s["ads_alert_days"] = int(s["ads_alert_days"])
        s["launch_dates"] = {str(k): str(v)[:10] for k, v in (s.get("launch_dates") or {}).items() if v}
        if s.get("start_rule") not in ("action", "drop", "first_sale"):
            s["start_rule"] = "action"
        hh, mm = str(s["daily_at"]).split(":")
        s["daily_at"] = "%02d:%02d" % (int(hh) % 24, int(mm) % 60)
        write_json(SETTINGS_PATH, s)
        return s
