"""Группы SKU: какие карточки анализировать вместе.

Автоматический режим (настройка group_by, меняется во вкладке «Группы SKU»):
  created — по дате создания карточки в Озоне (по Москве): карточки, созданные в один день,
            = одна группа (одна партия); группа называется датой, например «2026-11-20»;
  name    — по названию товара после нормализации (регистр, кавычки, хвосты «(партия 3)», «v2», «#12»).
Если у карточки нет даты создания, она группируется по названию.
Ручную правку (source=manual) программа не трогает ни в каком режиме.
"""
import re

from . import config, db
from .perfreport import ru_date

MODES = {"created": "по дате создания карточки", "name": "по названию товара"}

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
    if mode == "created":
        d = created_date(created_at)
        if d:
            return d
    key = normalize(name)
    return key or (offer_id or "").strip().lower() or None


def mode():
    m = config.settings().get("group_by")
    return m if m in MODES else "created"


def sync_mart(shop):
    """Проставить актуальные группы во всей витрине магазина (в том числе в старых днях)."""
    db.connect().execute(
        """UPDATE mart_daily_sku SET group_key=(SELECT g.group_key FROM sku_groups g
                                              WHERE g.shop=mart_daily_sku.shop AND g.sku=mart_daily_sku.sku)
           WHERE shop=?""", (shop,))


def refresh_auto(shop):
    """Пересчитать автогруппы для SKU магазина, не трогая ручные."""
    m = mode()
    manual = {r["sku"] for r in db.rows("SELECT sku FROM sku_groups WHERE shop=? AND source='manual'", (shop,))}
    rows = []
    for r in db.rows("""SELECT s.sku, s.offer_id, p.name, p.created_at FROM dim_sku s
                        LEFT JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id
                        WHERE s.shop=?""", (shop,)):
        if r["sku"] in manual:
            continue
        rows.append({"shop": shop, "sku": r["sku"], "offer_id": r["offer_id"],
                     "group_key": propose(r["name"], r["offer_id"], r["created_at"], m), "source": "auto"})
    n = db.upsert("sku_groups", rows)
    sync_mart(shop)
    return n


def set_mode(new_mode):
    if new_mode not in MODES:
        raise ValueError("Режим группировки: %s" % ", ".join(MODES))
    config.save_settings({"group_by": new_mode})
    from . import shops
    for s in shops.all_shops():
        refresh_auto(s["code"])


def set_manual(shop, sku, group_key):
    """Задать группу вручную. Пустая группа — вернуть автоматическую."""
    if not (group_key or "").strip():
        db.update("sku_groups", {"shop": shop, "sku": int(sku)}, {"source": "auto"})
        refresh_auto(shop)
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
        for sku in skus:
            db.update("sku_groups", {"shop": shop, "sku": sku}, {"source": "auto"})
        refresh_auto(shop)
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
    return set_many(shop, skus, new)


def listing(shop, schemes=None):
    """Товары магазина с группами. sold: 1/0 — продавался ли по выбранным схемам, None — заказы не собраны."""
    rows = db.rows("""SELECT g.shop, g.sku, g.offer_id, g.group_key, g.source, p.name, p.created_at
                      FROM sku_groups g
                      LEFT JOIN dim_sku s ON s.shop=g.shop AND s.sku=g.sku
                      LEFT JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id
                      WHERE g.shop=? ORDER BY g.group_key, p.created_at, g.sku""", (shop,))
    sold = None
    if schemes:
        ph = ",".join("?" * len(schemes))
        args = [shop] + list(schemes)
        if db.rows("SELECT 1 FROM hist_posting_item WHERE shop=? AND scheme IN (%s) LIMIT 1" % ph, args):
            sold = {r["sku"] for r in db.rows(
                """SELECT DISTINCT sku FROM hist_posting_item WHERE shop=? AND scheme IN (%s)
                   AND COALESCE(status,'') NOT LIKE 'cancelled%%'""" % ph, args)}
    for r in rows:
        r["created_date"] = created_date(r.pop("created_at"))
        r["sold"] = None if sold is None else (1 if r["sku"] in sold else 0)
    return rows
