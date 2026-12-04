"""Группы SKU: партии одной модели (у каждой партии карт и флешек свой SKU).

Программа предлагает группу сама: одинаковое название товара после нормализации
(регистр, пробелы, кавычки, хвосты вида «(партия 3)», «v2», «#12») = одна группа.
Ручную правку (source=manual) программа больше не трогает.
"""
import re

from . import config, db

_TAIL = re.compile(r"(\s*[\(\[]?\s*(партия|п\.|batch|lot|v|ver|#|№)\s*\d+\s*[\)\]]?)+\s*$", re.I)


def normalize(name):
    s = (name or "").lower().replace("ё", "е")
    s = re.sub(r"[«»\"'`]", "", s)
    s = _TAIL.sub("", s)
    s = re.sub(r"[\s,;]+", " ", s).strip(" -_.")
    return s


def propose(name, offer_id):
    key = normalize(name)
    return key or (offer_id or "").strip().lower() or None


def refresh_auto(shop):
    """Пересчитать автогруппы для SKU магазина, не трогая ручные."""
    manual = {r["sku"] for r in db.rows("SELECT sku FROM sku_groups WHERE shop=? AND source='manual'", (shop,))}
    rows = []
    for r in db.rows("""SELECT s.sku, s.offer_id, p.name FROM dim_sku s
                        LEFT JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id
                        WHERE s.shop=?""", (shop,)):
        if r["sku"] in manual:
            continue
        rows.append({"shop": shop, "sku": r["sku"], "offer_id": r["offer_id"],
                     "group_key": propose(r["name"], r["offer_id"]), "source": "auto"})
    return db.upsert("sku_groups", rows)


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


def listing(shop):
    return db.rows("""SELECT g.shop, g.sku, g.offer_id, g.group_key, g.source, p.name
                      FROM sku_groups g
                      LEFT JOIN dim_sku s ON s.shop=g.shop AND s.sku=g.sku
                      LEFT JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id
                      WHERE g.shop=? ORDER BY g.group_key, g.sku""", (shop,))
