"""Группы SKU: какие карточки анализировать вместе.

Автоматический режим (настройка group_by, меняется во вкладке «Группы SKU»):
  created — по дате создания карточки (по Москве) и типу товара: в группу попадают карточки одного типа
            (карты памяти — только с картами памяти), созданные в один день или на день позже первой карточки
            группы (погрешность — 1 день). Группа называется «тип дата», например «Карта памяти 20.11.2026»;
  name    — по названию товара после нормализации (регистр, кавычки, хвосты «(партия 3)», «v2», «#12»).
Если у карточки нет даты создания, она группируется по названию.

Уже назначенные группы не пересчитываются: автоматически определяется группа только для новых карточек
(новая карточка может присоединиться к подходящей автогруппе). Всё заново — только при смене режима.
Ручную правку (source=manual) программа не трогает ни в каком режиме.
"""
import re
from datetime import date

from . import config, db
from .perfreport import ru_date

TOLERANCE_DAYS = 1

MODES = {"created": "по типу товара и дате создания", "name": "по названию товара"}

_TAIL = re.compile(r"(\s*[\(\[]?\s*(партия|п\.|batch|lot|v|ver|#|№)\s*\d+\s*[\)\]]?)+\s*$", re.I)


def normalize(name):
    s = (name or "").lower().replace("ё", "е")
    s = re.sub(r"[«»\"'`]", "", s)
    s = _TAIL.sub("", s)
    s = re.sub(r"[\s,;]+", " ", s).strip(" -_.")
    return s


def created_date(created_at):
    """'2026-11-19T22:10:00Z' → '2026-11-20' (дата по Москве)."""
    return ru_date(created_at) if created_at else None


def propose(name, offer_id, created_at=None, mode="created"):
    """Ключ группы по названию (режим name и карточки без даты создания)."""
    if mode == "created":
        d = created_date(created_at)
        if d:
            return d
    key = normalize(name)
    return key or (offer_id or "").strip().lower() or None


def _label(r):
    return (r.get("type_name") or r.get("category_name")
            or ("Тип %s" % r["type_id"] if r.get("type_id") else "Без категории"))


def auto_name(r, d):
    """«Карта памяти 20.11.2026»."""
    return "%s %s.%s.%s" % (_label(r), d[8:10], d[5:7], d[:4])


def assign(new, existing, m="created"):
    """Группы для новых карточек. new — [{sku, name, offer_id, created_at, type_id, …}],
    existing — уже назначенные автогруппы [{group_key, type_id, created_date}]. → {sku: group_key}."""
    out = {}
    if m != "created":
        for r in new:
            out[r["sku"]] = propose(r["name"], r["offer_id"], None, "name")
        return out
    # автогруппы: тип → [(первая дата группы, ключ)]; группа одного типа, иначе к ней не присоединяем
    groups = {}
    by_key = {}
    for e in existing:
        by_key.setdefault(e["group_key"], []).append(e)
    for key, members in by_key.items():
        types = {x["type_id"] for x in members}
        dates = [x["created_date"] for x in members if x["created_date"]]
        if len(types) == 1 and dates:
            groups.setdefault(types.pop(), []).append((min(dates), key))
    for r in sorted(new, key=lambda x: (created_date(x["created_at"]) or "9999", x["sku"])):
        d = created_date(r["created_at"])
        if not d:
            out[r["sku"]] = propose(r["name"], r["offer_id"], None, "name")
            continue
        dd = date.fromisoformat(d)
        best = None
        for first, key in groups.get(r["type_id"], []):
            gap = (dd - date.fromisoformat(first)).days
            if abs(gap) <= TOLERANCE_DAYS and (best is None or abs(gap) < best[0]):
                best = (abs(gap), key)
        if best:
            out[r["sku"]] = best[1]
            continue
        key = auto_name(r, d)
        out[r["sku"]] = key
        groups.setdefault(r["type_id"], []).append((d, key))
    return out


def mode():
    m = config.settings().get("group_by")
    return m if m in MODES else "created"


def sync_mart(shop):
    """Проставить актуальные группы во всей витрине магазина (в том числе в старых днях)."""
    db.connect().execute(
        """UPDATE mart_daily_sku SET group_key=(SELECT g.group_key FROM sku_groups g
                                              WHERE g.shop=mart_daily_sku.shop AND g.sku=mart_daily_sku.sku)
           WHERE shop=? AND group_key IS NOT (SELECT g.group_key FROM sku_groups g
                                              WHERE g.shop=mart_daily_sku.shop AND g.sku=mart_daily_sku.sku)""", (shop,))


def _cards(shop):
    """Карточки магазина + SKU, которые есть только в заказах (карточку Озон больше не отдаёт): у них группа
    определяется по названию и артикулу из заказа — иначе проданный товар остаётся без группы вовсе."""
    rows = db.rows("""SELECT s.sku, s.offer_id, p.name, p.created_at, p.type_id, c.type_name, c.category_name
                      FROM dim_sku s
                      LEFT JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id
                      LEFT JOIN dim_category c ON c.description_category_id=p.description_category_id
                                              AND c.type_id=p.type_id
                      WHERE s.shop=? AND COALESCE(p.rfbs_only, 0)=0""", (shop,))
    rows += db.rows("""SELECT i.sku, MAX(i.offer_id) offer_id, MAX(i.name) name, NULL created_at, NULL type_id,
                              NULL type_name, NULL category_name
                       FROM hist_posting_item i WHERE i.shop=? AND i.sku IS NOT NULL
                       AND NOT EXISTS (SELECT 1 FROM dim_sku s WHERE s.shop=i.shop AND s.sku=i.sku)
                       GROUP BY i.sku""", (shop,))
    return rows


_DATE_KEY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def display_name(shop, key, types=None):
    """Отображаемое имя группы. Ключ-дата («2026-10-26» — так автогруппы назывались в ранних версиях) → «Тип 26.10.2026»
    по типу товаров группы (разные типы — «Партия 26.10.2026»); остальные ключи — как есть. Ключ не меняется."""
    if not key or not _DATE_KEY.match(key):
        return key
    if types is None:
        types = {_label(r) for r in db.rows(
            """SELECT p.type_id, c.type_name, c.category_name FROM sku_groups g
               JOIN dim_sku s ON s.shop=g.shop AND s.sku=g.sku
               JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id
               LEFT JOIN dim_category c ON c.description_category_id=p.description_category_id AND c.type_id=p.type_id
               WHERE g.shop=? AND g.group_key=? AND p.type_id IS NOT NULL""", (shop, key))}
    label = types.pop() if len(types) == 1 else "Партия"
    return "%s %s.%s.%s" % (label, key[8:10], key[5:7], key[:4])


def refresh_names(shop):
    """sku_groups.group_name — отображаемое имя каждой группы магазина."""
    c = db.connect()
    for (key,) in c.execute("SELECT DISTINCT group_key FROM sku_groups WHERE shop=?", (shop,)).fetchall():
        c.execute("UPDATE sku_groups SET group_name=? WHERE shop=? AND group_key=? AND group_name IS NOT ?",
                  (display_name(shop, key), shop, key, display_name(shop, key)))


def unlinked(shop):
    """Проданные товары без группы: [{sku, offer_id}] — должно быть пусто."""
    return db.rows("""SELECT DISTINCT i.sku, i.offer_id FROM hist_posting_item i WHERE i.shop=? AND i.sku IS NOT NULL
                      AND NOT EXISTS (SELECT 1 FROM sku_groups g WHERE g.shop=i.shop AND g.sku=i.sku)
                      AND NOT EXISTS (SELECT 1 FROM dim_sku s JOIN dim_product p ON p.shop=s.shop
                                      AND p.product_id=s.product_id WHERE s.shop=i.shop AND s.sku=i.sku
                                      AND p.rfbs_only=1)""", (shop,))


REQUEST_DAYS = 60     # сколько дней после создания карточки ищутся по файлу «Характеристик»


def chars_requests(shop, path=None):
    """Заявки «+ Новая партия» из «Характеристик Ozon» для магазина: [{offer_id, product_id, group}].
    Файл чужой — только читаем; нет файла или он битый — пусто. Магазин — по коду «Статистики» или по Client-Id."""
    import json
    from datetime import datetime, timedelta
    path = path or config.CHARS_GROUPS
    try:
        with open(path, encoding="utf-8") as f:
            items = (json.load(f) or {}).get("items") or []
    except (OSError, ValueError, AttributeError):
        return []
    from . import shops
    s = shops.get(shop) or {}
    cid = str(s.get("client_id") or "").strip()
    cutoff = (datetime.now() - timedelta(days=REQUEST_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")
    out = []
    for x in items:
        if not isinstance(x, dict) or not str(x.get("group") or "").strip():
            continue
        mine = x.get("shop") == shop if x.get("shop") else (cid and str(x.get("client_id") or "").strip() == cid)
        if mine and str(x.get("at") or "") >= cutoff:
            out.append({"offer_id": str(x.get("offer_id") or ""), "product_id": int(x.get("product_id") or 0),
                        "group": str(x["group"]).strip()})
    return out


def apply_chars_requests(shop, have):
    """Карточки новой партии из «Характеристик» → их группа (ручная). Уже ручную группу не трогаем: её мог
    поправить пользователь. have — {sku: {group_key, source}}; дополняется. → сколько записано."""
    reqs = chars_requests(shop)
    if not reqs:
        return 0
    by_pid = {r["product_id"]: r["group"] for r in reqs if r["product_id"]}
    by_off = {r["offer_id"].lower(): r["group"] for r in reqs if r["offer_id"]}
    now = config.iso(config.now_utc())
    rows = []
    for r in db.rows("SELECT sku, product_id, offer_id FROM dim_sku WHERE shop=?", (shop,)):
        g = by_pid.get(r["product_id"]) or by_off.get(str(r["offer_id"] or "").lower())
        cur = have.get(r["sku"])
        if not g or (cur and (cur["source"] == "manual" or cur["group_key"] == g)):
            continue
        rows.append({"shop": shop, "sku": r["sku"], "offer_id": r["offer_id"], "group_key": g, "source": "manual",
                     "collected_at": now})
        have[r["sku"]] = {"sku": r["sku"], "group_key": g, "source": "manual"}
    if rows:
        db.upsert("sku_groups", rows)
    return len(rows)


def refresh_auto(shop, recompute=False):
    """Определить автогруппы для карточек без группы (recompute — все автоматические заново). Ручные не трогаем.
    Сначала — группы новых партий из «Характеристик Ozon» (apply_chars_requests)."""
    m = mode()
    have = {r["sku"]: r for r in db.rows("SELECT sku, group_key, source FROM sku_groups WHERE shop=?", (shop,))}
    if recompute:
        db.connect().execute("DELETE FROM sku_groups WHERE shop=? AND source='auto'", (shop,))
        have = {k: v for k, v in have.items() if v["source"] == "manual"}
    n_req = apply_chars_requests(shop, have)
    cards = _cards(shop)
    # карточку без данных товара (пришла из цен раньше, чем из «Товаров») не группируем: иначе группа
    # определится по неполным данным и потом уже не поменяется
    new = [r for r in cards if r["sku"] not in have and (r["created_at"] or r["name"])]
    if not new:
        refresh_names(shop)
        sync_mart(shop)
        return n_req
    info = {r["sku"]: r for r in cards}
    existing = [{"group_key": v["group_key"], "type_id": info[k]["type_id"],
                 "created_date": created_date(info[k]["created_at"])}
                for k, v in have.items() if v["source"] == "auto" and k in info]
    keys = assign(new, existing, m)
    n = db.upsert("sku_groups", [{"shop": shop, "sku": r["sku"], "offer_id": r["offer_id"],
                                  "group_key": keys[r["sku"]], "source": "auto"} for r in new if keys.get(r["sku"])])
    refresh_names(shop)
    sync_mart(shop)
    return n + n_req


def set_mode(new_mode):
    if new_mode not in MODES:
        raise ValueError("Режим группировки: %s" % ", ".join(MODES))
    config.save_settings({"group_by": new_mode})
    from . import shops
    for s in shops.all_shops():
        refresh_auto(s["code"], recompute=True)


def _reset(shop, skus):
    """Вернуть товарам автоматическую группу: определяются заново, как новые карточки."""
    con = db.connect()
    for sku in skus:
        con.execute("DELETE FROM sku_groups WHERE shop=? AND sku=?", (shop, sku))
    refresh_auto(shop)


def set_manual(shop, sku, group_key):
    """Задать группу вручную. Пустая группа — вернуть автоматическую."""
    if not (group_key or "").strip():
        _reset(shop, [int(sku)])
        return
    off = db.rows("SELECT offer_id FROM dim_sku WHERE shop=? AND sku=?", (shop, int(sku)))
    db.upsert("sku_groups", [{"shop": shop, "sku": int(sku), "offer_id": off[0]["offer_id"] if off else None,
                              "group_key": group_key.strip(), "source": "manual",
                              "collected_at": config.iso(config.now_utc())}])
    sync_mart(shop)


def set_many(shop, skus, group_key):
    """Перенести несколько товаров в группу (новую или существующую). Пустая группа — вернуть автоматические."""
    group_key = (group_key or "").strip()
    skus = [int(x) for x in skus]
    if not group_key:
        _reset(shop, skus)
        return len(skus)
    off = {r["sku"]: r["offer_id"] for r in db.rows("SELECT sku, offer_id FROM dim_sku WHERE shop=?", (shop,))}
    now = config.iso(config.now_utc())
    db.upsert("sku_groups", [{"shop": shop, "sku": sku, "offer_id": off.get(sku), "group_key": group_key,
                              "source": "manual", "collected_at": now} for sku in skus])
    sync_mart(shop)
    return len(skus)


def rename(shop, old, new):
    """Переименовать группу: все её товары получают новую группу (становятся ручными)."""
    skus = [r["sku"] for r in db.rows("SELECT sku FROM sku_groups WHERE shop=? AND group_key=?", (shop, old))]
    if not (new or "").strip():
        raise ValueError("Укажите новое название группы")
    n = set_many(shop, skus, new)
    # конкуренты группы и их цены переезжают вместе с группой (если в новой группе такого ещё нет)
    c = db.connect()
    new = new.strip()
    for t in ("dim_competitor", "snap_competitor_price"):
        c.execute("UPDATE OR IGNORE %s SET group_key=? WHERE shop=? AND group_key=?" % t, (new, shop, old))
    return n


def listing(shop, schemes=None):
    """Товары магазина с группами. sold: 1/0 — продавался ли по выбранным схемам, None — заказы не собраны."""
    rows = db.rows("""SELECT g.shop, g.sku, g.offer_id, g.group_key, g.source, p.name, p.created_at
                      FROM sku_groups g
                      LEFT JOIN dim_sku s ON s.shop=g.shop AND s.sku=g.sku
                      LEFT JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id
                      WHERE g.shop=? AND COALESCE(p.rfbs_only, 0)=0
                      ORDER BY g.group_key, p.created_at, g.sku""", (shop,))
    sold = None
    if schemes:
        ph = ",".join("?" * len(schemes))
        args = [shop] + list(schemes)
        if db.rows("SELECT 1 FROM hist_posting_item WHERE shop=? AND scheme IN (%s) LIMIT 1" % ph, args):
            sold = {r["sku"] for r in db.rows(
                """SELECT DISTINCT sku FROM hist_posting_item WHERE shop=? AND scheme IN (%s)
                   AND COALESCE(status,'') NOT LIKE 'cancelled%%'""" % ph, args)}
    names = {}
    for r in rows:
        if r["group_key"] not in names:
            names[r["group_key"]] = display_name(shop, r["group_key"])
        r["group_name"] = names[r["group_key"]]
        r["created_date"] = created_date(r.pop("created_at"))
        r["sold"] = None if sold is None else (1 if r["sku"] in sold else 0)
    return rows
