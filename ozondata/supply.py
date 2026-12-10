"""Заявки на поставку FBO — что едет и сколько обычно едет (для «Планирования» в программе «Поставки»).

mart_supply_eta  — по SKU и кластеру: сколько штук в незакрытых заявках и когда ожидается (дата таймслота).
supply_lead_time — фактический срок поставки по кластерам: медиана дней от создания заявки до приёмки на складе
                   (по заявкам, принятым за последние LEAD_DAYS дней).
Пересчитывается после каждого сбора заявок (collectors/supply.py).
"""
from datetime import date, datetime, timedelta

from . import config, db
from .discount import wquant

LEAD_DAYS = 60
STAGE = {"DATA_FILLING": "в заявке", "READY_TO_SUPPLY": "в заявке",
         "ACCEPTED_AT_SUPPLY_WAREHOUSE": "в пути", "IN_TRANSIT": "в пути",
         "ACCEPTANCE_AT_STORAGE_WAREHOUSE": "приёмка"}


def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def rebuild(shop):
    stamp = config.iso(config.now_utc())
    eta = {}
    for r in db.rows("""SELECT o.order_id, o.state, o.cluster_id, o.cluster_name, o.eta_date, i.sku, i.offer_id,
                               i.qty_declared FROM hist_supply_order o
                        JOIN hist_supply_order_item i ON i.shop=o.shop AND i.order_id=o.order_id
                                                     AND i.supply_id=o.supply_id
                        WHERE o.shop=? AND o.state IN (%s)""" % ",".join("?" * len(STAGE)), [shop] + list(STAGE)):
        k = (r["sku"], r["cluster_id"], r["eta_date"], STAGE[r["state"]])
        x = eta.setdefault(k, {"shop": shop, "sku": r["sku"], "offer_id": r["offer_id"], "cluster_id": r["cluster_id"],
                               "cluster_name": r["cluster_name"], "eta_date": r["eta_date"], "stage": k[3],
                               "qty": 0, "orders": set(), "computed_at": stamp})
        x["qty"] += r["qty_declared"] or 0
        x["orders"].add(r["order_id"])
    eta_rows = [dict(x, orders=len(x["orders"]), order_ids=",".join(str(i) for i in sorted(x["orders"])))
                for x in eta.values()]
    since = (config.now_msk().date() - timedelta(days=LEAD_DAYS)).isoformat()
    by = {}
    for r in db.rows("""SELECT order_id, cluster_id, MAX(cluster_name) cluster_name, MIN(created_at) created_at,
                               MIN(accepted_at) accepted_at
                        FROM hist_supply_order WHERE shop=? AND accepted_date >= ? AND state NOT IN ('CANCELLED',
                        'REJECTED_AT_SUPPLY_WAREHOUSE') GROUP BY order_id, cluster_id""", (shop, since)):
        a, b = _ts(r["created_at"]), _ts(r["accepted_at"])
        if a and b and b >= a:
            by.setdefault((r["cluster_id"], r["cluster_name"]), []).append(round((b - a).total_seconds() / 86400, 1))
    lead = []
    for (cid, name), days in by.items():
        pairs = [(d, 1) for d in days]
        lead.append({"shop": shop, "cluster_id": cid, "cluster_name": name, "orders": len(days),
                     "median_days": wquant(pairs, 0.5), "p25_days": wquant(pairs, 0.25), "p75_days": wquant(pairs, 0.75),
                     "min_days": min(days), "max_days": max(days), "window_from": since,
                     "window_to": config.now_msk().date().isoformat(), "computed_at": stamp})
    c = db.connect()
    c.execute("DELETE FROM mart_supply_eta WHERE shop=?", (shop,))
    c.execute("DELETE FROM supply_lead_time WHERE shop=?", (shop,))
    db.upsert("mart_supply_eta", eta_rows)
    db.upsert("supply_lead_time", lead)
    return len(eta_rows)


def view(shop):
    """Для «Поставок» и страницы: что едет (SKU × кластер × дата) и срок поставки по кластерам."""
    return {"eta": db.rows("""SELECT * FROM mart_supply_eta WHERE shop=? ORDER BY eta_date IS NULL, eta_date, cluster_name,
                              sku""", (shop,)),
            "lead_time": db.rows("SELECT * FROM supply_lead_time WHERE shop=? ORDER BY orders DESC", (shop,)),
            "today": date.today().isoformat()}
