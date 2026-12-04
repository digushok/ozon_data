"""База SQLite: описание таблиц (оно же — словарь данных), создание и запись с upsert.

Каждая таблица описана один раз в TABLES: из описания строятся CREATE TABLE, уникальный ключ
для upsert, фильтр периода при выгрузке и docs/03_data_dictionary.md.
"""
import sqlite3
import threading

from . import config


def T(name, title, kind, source, key, columns, period=None, note=""):
    return {"name": name, "title": title, "kind": kind, "source": source, "key": key,
            "columns": columns, "period": period, "note": note}


SHOP = ("shop", "TEXT", "Код магазина (M1, M2, …) из настроек")
COLLECTED = ("collected_at", "TEXT", "Когда строка записана или обновлена, UTC (ISO 8601)")

TABLES = [
    # ---------------- служебные ----------------
    T("runs", "Запуски сборщика", "service", "программа", ["run_id"], [
        ("run_id", "INTEGER", "Номер запуска"),
        ("trigger", "TEXT", "schedule — по расписанию, manual — кнопкой или из командной строки"),
        ("what", "TEXT", "Что собиралось (группы через запятую)"),
        ("shops", "TEXT", "Магазины через запятую"),
        ("started_at", "TEXT", "Начало, UTC"),
        ("finished_at", "TEXT", "Конец, UTC"),
        ("status", "TEXT", "running, ok, partial (часть методов упала), error"),
        ("summary", "TEXT", "Короткий отчёт: что собрано, сколько строк, что упало"),
    ], period="started_at"),
    T("run_methods", "Результат каждого сборщика в запуске", "service", "программа",
      ["run_id", "shop", "collector"], [
        ("run_id", "INTEGER", "Номер запуска (runs.run_id)"), SHOP,
        ("collector", "TEXT", "Сборщик (prices, products, …)"),
        ("status", "TEXT", "ok, skipped (нет прав или подписки), error"),
        ("rows", "INTEGER", "Сколько строк записано"),
        ("requests", "INTEGER", "Сколько запросов к Озону"),
        ("seconds", "REAL", "Длительность"),
        ("error", "TEXT", "Текст ошибки"),
        ("started_at", "TEXT", "Начало, UTC"),
    ], period="started_at"),
    T("snapshot_slots", "Плановые слоты снимков", "service", "программа", ["shop", "kind", "slot"], [
        SHOP,
        ("kind", "TEXT", "prices — снимки цен (каждые N часов), daily — ежедневный сбор"),
        ("slot", "TEXT", "Плановое время слота по Москве, YYYY-MM-DDTHH:MM"),
        ("status", "TEXT", "ok, partial, failed, missed (программа была выключена — не догоняется)"),
        ("run_id", "INTEGER", "Запуск, который закрыл слот"),
        ("done_at", "TEXT", "Когда слот закрыт, UTC"),
    ], period="slot"),
    T("raw_responses", "Сырые ответы Озона (указатели на файлы)", "service", "все методы", ["id"], [
        ("id", "INTEGER", "Номер"), SHOP,
        ("api", "TEXT", "seller или performance"),
        ("method", "TEXT", "Путь метода, например /v5/product/info/prices"),
        ("http_status", "INTEGER", "HTTP-код ответа"),
        ("file", "TEXT", "Файл относительно папки raw/ (JSON, сжатый gzip)"),
        ("run_id", "INTEGER", "Запуск"),
        COLLECTED,
    ], period="collected_at"),
    T("probe_results", "Проверка доступа к методам", "service", "пробный режим",
      ["shop", "api", "method"], [
        SHOP, ("api", "TEXT", "seller или performance"),
        ("method", "TEXT", "Путь метода"),
        ("block", "TEXT", "Блок данных (Товары, Цены, …)"),
        ("seq", "INTEGER", "Порядок проверки"),
        ("status", "TEXT", "ok, no_access (403/401 — нет прав или подписки), error, not_configured"),
        ("http_status", "INTEGER", "HTTP-код"),
        ("message", "TEXT", "Ответ Озона или пояснение"),
        COLLECTED,
    ]),
    T("sku_groups", "Группы SKU (партии одной модели)", "dim", "программа предлагает, можно править",
      ["shop", "sku"], [
        SHOP, ("sku", "INTEGER", "SKU Ozon"),
        ("offer_id", "TEXT", "Артикул"),
        ("group_key", "TEXT", "Группа — одна модель, у каждой партии которой свой SKU"),
        ("source", "TEXT", "auto — предложено программой, manual — задано вручную (программа не меняет)"),
        COLLECTED,
    ]),
    # ---------------- справочники ----------------
    T("dim_product", "Товары", "dim", "/v3/product/list + /v3/product/info/list", ["shop", "product_id"], [
        SHOP,
        ("product_id", "INTEGER", "ID товара Ozon (product_id)"),
        ("sku", "INTEGER", "SKU Ozon (основной; при FBO и FBS с одним SKU — схема SDS)"),
        ("offer_id", "TEXT", "Артикул продавца"),
        ("name", "TEXT", "Название"),
        ("barcode", "TEXT", "Штрихкоды через запятую"),
        ("description_category_id", "INTEGER", "ID категории"),
        ("type_id", "INTEGER", "ID типа товара"),
        ("model_id", "INTEGER", "ID модели (объединённая карточка)"),
        ("created_at", "TEXT", "Когда товар создан в Озоне"),
        ("updated_at", "TEXT", "Когда товар последний раз менялся"),
        ("is_archived", "INTEGER", "1 — в архиве (вручную или автоматически)"),
        ("is_discounted", "INTEGER", "1 — уценённый товар"),
        ("is_super", "INTEGER", "1 — супер-товар"),
        ("status", "TEXT", "Статус товара (status_name)"),
        ("moderate_status", "TEXT", "Статус модерации"),
        ("visible", "INTEGER", "1 — виден покупателям (есть цена и остаток)"),
        ("vat", "TEXT", "Ставка НДС"),
        ("volume_weight", "REAL", "Объёмный вес"),
        ("first_seen_at", "TEXT", "Когда программа впервые увидела товар, UTC"),
        COLLECTED,
    ]),
    T("dim_sku", "SKU и связь с товаром и артикулом", "dim", "/v3/product/info/list (sources)",
      ["shop", "sku"], [
        SHOP, ("sku", "INTEGER", "SKU Ozon"),
        ("product_id", "INTEGER", "ID товара"),
        ("offer_id", "TEXT", "Артикул"),
        ("source", "TEXT", "Схема SKU: SDS, FBO, FBS"),
        ("first_seen_at", "TEXT", "Когда программа впервые увидела SKU, UTC"),
        COLLECTED,
    ]),
    # ---------------- снимки ----------------
    T("snap_price", "Снимки цен и индекса цен", "snapshot", "/v5/product/info/prices",
      ["shop", "slot", "product_id"], [
        SHOP,
        ("slot", "TEXT", "Слот снимка по Москве, YYYY-MM-DDTHH:MM"),
        ("snapshot_at", "TEXT", "Фактическое время снимка, UTC"),
        ("date_msk", "TEXT", "Дата снимка по Москве"),
        ("product_id", "INTEGER", "ID товара"),
        ("sku", "INTEGER", "SKU (из справочника товаров)"),
        ("offer_id", "TEXT", "Артикул"),
        ("price", "REAL", "Цена продавца без акций (выше неё цену для покупателя не поднимут)"),
        ("old_price", "REAL", "Цена до скидки — зачёркнутая"),
        ("min_price", "REAL", "Минимальная цена (порог для автоакций и стратегий)"),
        ("marketing_seller_price", "REAL", "Цена с учётом акций продавца, без скидки за счёт Ozon"),
        ("net_price", "REAL", "Себестоимость, если указана"),
        ("retail_price", "REAL", "Цена поставщика по договору"),
        ("currency", "TEXT", "Валюта цен"),
        ("auto_action_enabled", "INTEGER", "1 — включено автоприменение акций"),
        ("auto_add_to_actions_enabled", "INTEGER", "1 — включено автодобавление в акции"),
        ("ozon_actions_exist", "INTEGER", "1 — к товару можно применить акцию за счёт Ozon"),
        ("seller_actions_count", "INTEGER", "Сколько маркетинговых акций продавца действует"),
        ("seller_actions_json", "TEXT", "Акции продавца: название, даты, скидка (JSON)"),
        ("color_index", "TEXT", "Итоговый индекс цены: SUPER, GREEN, YELLOW, RED, WITHOUT_INDEX"),
        ("idx_ozon_value", "REAL", "Индекс цены относительно конкурентов на Ozon"),
        ("idx_ozon_color", "TEXT", "Цвет индекса на Ozon"),
        ("idx_ozon_min_price", "REAL", "Минимальная цена конкурентов на Ozon (в валюте продавца)"),
        ("idx_external_value", "REAL", "Индекс относительно других площадок"),
        ("idx_external_color", "TEXT", "Цвет индекса по другим площадкам"),
        ("idx_external_min_price", "REAL", "Минимальная цена конкурентов на других площадках"),
        ("idx_self_value", "REAL", "Индекс относительно вашей цены на других площадках"),
        ("idx_self_color", "TEXT", "Цвет индекса по вашим площадкам"),
        ("idx_self_min_price", "REAL", "Ваша минимальная цена на других площадках"),
        ("sales_percent_fbo", "REAL", "Комиссия за продажу FBO, %"),
        ("fbo_deliv_to_customer", "REAL", "Последняя миля FBO, ₽"),
        ("fbo_direct_flow_min", "REAL", "Магистраль FBO от, ₽"),
        ("fbo_direct_flow_max", "REAL", "Магистраль FBO до, ₽"),
        ("fbo_return_flow", "REAL", "Возврат и отмена FBO, ₽"),
        ("acquiring", "REAL", "Максимальная комиссия за эквайринг, ₽"),
        ("volume_weight", "REAL", "Объёмный вес"),
        COLLECTED,
    ], period="date_msk"),
    T("snap_price_details", "Снимки цены покупателя (Premium Pro)", "snapshot", "/v1/product/prices/details",
      ["shop", "slot", "sku"], [
        SHOP,
        ("slot", "TEXT", "Слот снимка по Москве"),
        ("snapshot_at", "TEXT", "Фактическое время снимка, UTC"),
        ("date_msk", "TEXT", "Дата снимка по Москве"),
        ("sku", "INTEGER", "SKU"),
        ("offer_id", "TEXT", "Артикул"),
        ("customer_price", "REAL", "Цена, которую видит покупатель"),
        ("price", "REAL", "Цена продавца без акций"),
        ("ozon_discount_percent", "REAL", "Скидка за счёт Ozon, %"),
        ("buyer_to_seller_ratio", "REAL", "customer_price / price"),
        ("external_min_price", "REAL", "Минимальная цена конкурента (по первому индексу)"),
        ("external_price_index", "REAL", "Индекс цены относительно конкурента"),
        ("external_url", "TEXT", "Ссылка на товар конкурента"),
        ("self_min_price", "REAL", "Ваша минимальная цена на других площадках"),
        ("self_price_index", "REAL", "Индекс относительно ваших площадок"),
        ("wb_index", "REAL", "Индекс цены на Wildberries"),
        ("wb_min_price", "REAL", "Минимальная цена на Wildberries"),
        ("indexes_json", "TEXT", "Все индексы как пришли (JSON)"),
        COLLECTED,
    ], period="date_msk"),
    # ---------------- витрина ----------------
    T("mart_daily_sku", "Витрина по дням: магазин × SKU × дата", "mart",
      "считается из снимков и истории после каждого сбора", ["shop", "sku", "date_msk"], [
        SHOP,
        ("date_msk", "TEXT", "Дата по Москве"),
        ("sku", "INTEGER", "SKU"),
        ("product_id", "INTEGER", "ID товара"),
        ("offer_id", "TEXT", "Артикул"),
        ("name", "TEXT", "Название товара"),
        ("group_key", "TEXT", "Группа SKU (модель) — sku_groups"),
        ("price_eod", "REAL", "Цена продавца без акций на конец дня (последний снимок дня)"),
        ("old_price_eod", "REAL", "Зачёркнутая цена на конец дня"),
        ("min_price_eod", "REAL", "Минимальная цена на конец дня"),
        ("seller_price_eod", "REAL", "Цена с акциями продавца (marketing_seller_price) на конец дня"),
        ("seller_price_avg", "REAL", "Средняя цена с акциями продавца по снимкам дня"),
        ("customer_price_eod", "REAL", "Цена покупателя на конец дня (Premium Pro)"),
        ("customer_price_avg", "REAL", "Средняя цена покупателя по снимкам дня"),
        ("buyer_share_eod", "REAL", "Доля: цена покупателя / цена с акциями продавца, конец дня"),
        ("buyer_share_avg", "REAL", "Та же доля, среднее по снимкам дня"),
        ("ozon_discount_pct_eod", "REAL", "Скидка за счёт Ozon, %, конец дня"),
        ("color_index_eod", "TEXT", "Индекс цены (цвет) на конец дня"),
        ("idx_ozon_value_eod", "REAL", "Индекс цены относительно конкурентов на Ozon, конец дня"),
        ("idx_external_value_eod", "REAL", "Индекс относительно других площадок, конец дня"),
        ("auto_action_enabled_eod", "INTEGER", "Автоприменение акций включено, конец дня"),
        ("seller_actions_count_eod", "INTEGER", "Сколько акций продавца действует, конец дня"),
        ("price_changes", "INTEGER", "Сколько раз за день менялась цена с акциями продавца (по снимкам)"),
        ("snapshots", "INTEGER", "Сколько снимков цен было за день"),
        ("snapshot_missed", "INTEGER", "1 — в этот день были пропущенные слоты снимков"),
        COLLECTED,
    ], period="date_msk",
      note="Колонки заказов, выручки, ДРР, остатков, акций, рейтинга добавляются по мере подключения блоков."),
]

TABLE_BY_NAME = {t["name"]: t for t in TABLES}

_local = threading.local()
_init_lock = threading.Lock()
_initialized = set()


def connect(path=None):
    """Отдельное соединение на поток. WAL — чтобы интерфейс читал, пока идёт сбор."""
    path = path or config.DB_PATH
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = _local.conns = {}
    c = conns.get(path)
    if c is None:
        c = sqlite3.connect(path, timeout=60, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA foreign_keys=OFF")
        conns[path] = c
        with _init_lock:
            if path not in _initialized:
                init(c)
                _initialized.add(path)
    return c


def close_all():
    for c in (getattr(_local, "conns", None) or {}).values():
        c.close()
    _local.conns = {}


def _ddl(t):
    cols = []
    for name, typ, _ in t["columns"]:
        if t["key"] == [name] and typ == "INTEGER" and name in ("run_id", "id"):
            cols.append("%s INTEGER PRIMARY KEY AUTOINCREMENT" % name)
        else:
            cols.append("%s %s" % (name, typ))
    return "CREATE TABLE IF NOT EXISTS %s (%s)" % (t["name"], ", ".join(cols))


def init(c):
    for t in TABLES:
        c.execute(_ddl(t))
        have = {r[1] for r in c.execute("PRAGMA table_info(%s)" % t["name"])}
        for name, typ, _ in t["columns"]:          # новые колонки в старой базе
            if name not in have:
                c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (t["name"], name, typ))
        if not (len(t["key"]) == 1 and t["key"][0] in ("run_id", "id")):
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_%s ON %s (%s)"
                      % (t["name"], t["name"], ", ".join(t["key"])))
        if t["period"] and "shop" in [x[0] for x in t["columns"]]:
            c.execute("CREATE INDEX IF NOT EXISTS ix_%s_period ON %s (shop, %s)"
                      % (t["name"], t["name"], t["period"]))


KEEP_ON_UPDATE = ("first_seen_at",)


def upsert(table, rows, c=None):
    """Запись по естественному ключу: повторный запуск обновляет строку, а не добавляет дубль."""
    if not rows:
        return 0
    c = c or connect()
    t = TABLE_BY_NAME[table]
    names = [x[0] for x in t["columns"]]
    stamp = config.iso(config.now_utc())
    for r in rows:
        r.setdefault("collected_at", stamp)
        if "first_seen_at" in names:
            r.setdefault("first_seen_at", stamp)
    cols = [n for n in names if any(n in r for r in rows)]
    upd = [n for n in cols if n not in t["key"] and n not in KEEP_ON_UPDATE]
    sql = "INSERT INTO %s (%s) VALUES (%s) ON CONFLICT (%s) DO %s" % (
        table, ", ".join(cols), ", ".join("?" * len(cols)), ", ".join(t["key"]),
        ("UPDATE SET " + ", ".join("%s=excluded.%s" % (n, n) for n in upd)) if upd else "NOTHING")
    c.execute("BEGIN")
    try:
        c.executemany(sql, [tuple(r.get(n) for n in cols) for r in rows])
        c.execute("COMMIT")
    except Exception:
        c.execute("ROLLBACK")
        raise
    return len(rows)


def insert(table, row, c=None):
    c = c or connect()
    cols = list(row)
    cur = c.execute("INSERT INTO %s (%s) VALUES (%s)" % (table, ", ".join(cols), ", ".join("?" * len(cols))),
                    tuple(row[k] for k in cols))
    return cur.lastrowid


def update(table, key, values, c=None):
    c = c or connect()
    sets = ", ".join("%s=?" % k for k in values)
    where = " AND ".join("%s=?" % k for k in key)
    c.execute("UPDATE %s SET %s WHERE %s" % (table, sets, where), tuple(values.values()) + tuple(key.values()))


def rows(sql, args=(), c=None):
    c = c or connect()
    return [dict(r) for r in c.execute(sql, args)]


def counts(c=None):
    c = c or connect()
    out = {}
    for t in TABLES:
        out[t["name"]] = c.execute("SELECT COUNT(*) FROM %s" % t["name"]).fetchone()[0]
    return out
