"""Витрина mart_daily_sku: магазин × SKU × дата.

Пересчитывается после каждого сбора за затронутые дни (по умолчанию — последние history_days).
Снимки: «на конец дня» = последний снимок этой даты по Москве.
"""
from collections import defaultdict
from datetime import date, timedelta

from . import config, db

# Метрики для вкладки «Аналитика»: колонка витрины, подпись, единица, как сводить в итог по SKU.
METRICS = [
    ("buyer_share_avg", "Доля: цена покупателя / цена продавца", "ratio", "avg"),
    ("customer_price_avg", "Цена покупателя (средняя за день)", "rub", "avg"),
    ("seller_price_avg", "Цена с акциями продавца (средняя)", "rub", "avg"),
    ("ozon_discount_pct_eod", "Скидка за счёт Ozon, %", "pct", "avg"),
    ("price_eod", "Цена продавца без акций", "rub", "avg"),
    ("old_price_eod", "Зачёркнутая цена", "rub", "avg"),
    ("min_price_eod", "Минимальная цена", "rub", "avg"),
    ("idx_ozon_value_eod", "Индекс цены к конкурентам на Ozon", "num", "avg"),
    ("idx_external_value_eod", "Индекс цены к другим площадкам", "num", "avg"),
    ("price_changes", "Смен цены за день", "int", "sum"),
]
METRIC_BY_ID = {m[0]: m for m in METRICS}


def _days(date_from, date_to):
    d, end = date.fromisoformat(date_from), date.fromisoformat(date_to)
    while d <= end:
        yield d.isoformat()
        d += timedelta(days=1)


def rebuild(shop, date_from=None, date_to=None):
    today = config.now_msk().date()
    date_to = date_to or today.isoformat()
    date_from = date_from or (today - timedelta(days=int(config.settings()["history_days"]))).isoformat()
    names = {r["sku"]: r for r in db.rows(
        """SELECT s.sku, s.product_id, s.offer_id, p.name, g.group_key FROM dim_sku s
           LEFT JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id
           LEFT JOIN sku_groups g ON g.shop=s.shop AND g.sku=s.sku WHERE s.shop=?""", (shop,))}
    rows = defaultdict(dict)

    prices = db.rows("""SELECT * FROM snap_price WHERE shop=? AND date_msk BETWEEN ? AND ? AND sku IS NOT NULL
                        ORDER BY slot""", (shop, date_from, date_to))
    by = defaultdict(list)
    for r in prices:
        by[(r["sku"], r["date_msk"])].append(r)
    for (sku, d), lst in by.items():
        last = lst[-1]
        sp = [x["marketing_seller_price"] for x in lst if x["marketing_seller_price"] is not None]
        changes = sum(1 for a, b in zip(sp, sp[1:]) if a != b)
        rows[(sku, d)].update({
            "price_eod": last["price"], "old_price_eod": last["old_price"], "min_price_eod": last["min_price"],
            "seller_price_eod": last["marketing_seller_price"],
            "seller_price_avg": round(sum(sp) / len(sp), 2) if sp else None,
            "color_index_eod": last["color_index"], "idx_ozon_value_eod": last["idx_ozon_value"],
            "idx_external_value_eod": last["idx_external_value"],
            "auto_action_enabled_eod": last["auto_action_enabled"],
            "seller_actions_count_eod": last["seller_actions_count"],
            "price_changes": changes, "snapshots": len(lst),
        })

    # цена покупателя — сопоставляем со снимком цены продавца того же слота
    seller_at = {(r["sku"], r["slot"]): r["marketing_seller_price"] for r in prices}
    det = db.rows("""SELECT * FROM snap_price_details WHERE shop=? AND date_msk BETWEEN ? AND ? ORDER BY slot""",
                  (shop, date_from, date_to))
    byd = defaultdict(list)
    for r in det:
        byd[(r["sku"], r["date_msk"])].append(r)
    for (sku, d), lst in byd.items():
        last = lst[-1]
        cps = [x["customer_price"] for x in lst if x["customer_price"] is not None]
        shares = []
        for x in lst:
            sp = seller_at.get((sku, x["slot"]))
            if x["customer_price"] and sp:
                shares.append(x["customer_price"] / sp)
        sp_last = seller_at.get((sku, last["slot"]))
        rows[(sku, d)].update({
            "customer_price_eod": last["customer_price"],
            "customer_price_avg": round(sum(cps) / len(cps), 2) if cps else None,
            "buyer_share_eod": round(last["customer_price"] / sp_last, 4) if last["customer_price"] and sp_last else None,
            "buyer_share_avg": round(sum(shares) / len(shares), 4) if shares else None,
            "ozon_discount_pct_eod": last["ozon_discount_percent"],
        })

    missed = {r["d"] for r in db.rows("""SELECT DISTINCT substr(slot,1,10) AS d FROM snapshot_slots
                                         WHERE shop=? AND status='missed' AND slot BETWEEN ? AND ?""",
                                      (shop, date_from, date_to + "T99"))}
    out = []
    for (sku, d), vals in rows.items():
        n = names.get(sku, {})
        r = {"shop": shop, "sku": sku, "date_msk": d, "product_id": n.get("product_id"),
             "offer_id": n.get("offer_id"), "name": n.get("name"), "group_key": n.get("group_key"),
             "snapshot_missed": 1 if d in missed else 0}
        r.update(vals)
        out.append(r)
    return db.upsert("mart_daily_sku", out)


def series(shop, metric, date_from, date_to, skus=None, group=None):
    """Данные для графика и таблицы: {sku: {date: value}} + итог по SKU."""
    col = METRIC_BY_ID[metric][0]
    q = """SELECT shop, sku, offer_id, name, group_key, date_msk, %s AS v FROM mart_daily_sku
           WHERE date_msk BETWEEN ? AND ?""" % col
    args = [date_from, date_to]
    if shop:
        q += " AND shop=?"
        args.append(shop)
    if group:
        q += " AND group_key=?"
        args.append(group)
    if skus:
        q += " AND sku IN (%s)" % ",".join("?" * len(skus))
        args += [int(s) for s in skus]
    rows = db.rows(q + " ORDER BY shop, sku, date_msk", args)
    items = {}
    for r in rows:
        key = "%s:%s" % (r["shop"], r["sku"])
        it = items.setdefault(key, {"key": key, "shop": r["shop"], "sku": r["sku"], "offer_id": r["offer_id"],
                                    "name": r["name"], "group": r["group_key"], "values": {}})
        if r["v"] is not None:
            it["values"][r["date_msk"]] = r["v"]
    agg = METRIC_BY_ID[metric][3]
    for it in items.values():
        vals = list(it["values"].values())
        it["total"] = (sum(vals) if agg == "sum" else sum(vals) / len(vals)) if vals else None
    return {"metric": metric, "dates": list(_days(date_from, date_to)), "items": list(items.values())}
