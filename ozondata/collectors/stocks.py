"""Остатки по кластерам и локальность продаж — раз в день.

/v1/analytics/stocks — остатки FBO в реальном времени по кластерам и складам: доступно к продаже, в пути,
                       среднесуточные продажи за 28 дней, на сколько дней хватит, статус ликвидности;
/v1/analytics/local-sale/items-clusters/info — индекс локальных продаж товара по кластерам доставки
                       и переплата за нелокальную доставку: за каждый день (первый сбор — 14 дней).
"""
from datetime import date, timedelta

from .. import db
from . import register
from .util import chunks, intv, num

LOCAL_FIRST_DAYS = 14


def parse_stocks(shop, items, date_msk, snapshot_at):
    out = []
    for it in items:
        sku = intv(it.get("sku"))
        if not sku:
            continue
        out.append({
            "shop": shop, "date_msk": date_msk, "snapshot_at": snapshot_at, "sku": sku,
            "cluster_id": intv(it.get("cluster_id")) or 0, "warehouse_id": intv(it.get("warehouse_id")) or 0,
            "offer_id": it.get("offer_id"), "cluster_name": it.get("cluster_name"),
            "warehouse_name": it.get("warehouse_name"),
            "available": intv(it.get("available_stock_count")), "valid": intv(it.get("valid_stock_count")),
            "transit": intv(it.get("transit_stock_count")), "requested": intv(it.get("requested_stock_count")),
            "replenishment": intv(it.get("inbound_replenishment")),
            "returns_in": intv(it.get("return_from_customer_stock_count")),
            "not_sold": intv(it.get("stock_not_being_sold")),
            "ads": num(it.get("ads")), "ads_cluster": num(it.get("ads_cluster")),
            "idc": num(it.get("idc")), "idc_cluster": num(it.get("idc_cluster")),
            "days_without_sales": intv(it.get("days_without_sales")),
            "days_without_sales_cluster": intv(it.get("days_without_sales_cluster")),
            "turnover_grade": it.get("turnover_grade"), "turnover_grade_cluster": it.get("turnover_grade_cluster"),
        })
    return out


@register(name="stocks_cluster", title="Остатки по кластерам", group="stocks", kind="snapshot",
          schedule="daily", order=50, tables=["snap_stock_cluster"])
def run_stocks(ctx):
    skus = [r["sku"] for r in db.rows("SELECT DISTINCT sku FROM dim_sku WHERE shop=?", (ctx.code,))]
    n = 0
    for part in chunks(skus, 100):
        r = ctx.seller.post("/v1/analytics/stocks", {"skus": [str(s) for s in part]})
        n += db.upsert("snap_stock_cluster", parse_stocks(ctx.code, r.get("items") or [], ctx.date_msk,
                                                          ctx.snapshot_at))
    return n


def parse_local(shop, items, day):
    out = []
    for it in items:
        m = it.get("metrics") or {}
        loc = m.get("local_data") or {}
        over = m.get("overpayment") or {}
        sku = intv(it.get("sku"))
        if not sku:
            continue
        out.append({"shop": shop, "date_msk": day, "sku": sku,
                    "cluster_to_id": intv(it.get("macrolocal_cluster_to_id")) or 0,
                    "local_index": num(loc.get("index")), "local_qty": intv(loc.get("local_quantity")),
                    "total_qty": intv(loc.get("total_quantity")),
                    "overpayment": num(over.get("total")), "non_local_delivery": num(over.get("non_local_delivery")),
                    "impact_share": num(m.get("impact_share")), "recommended_supply": intv(m.get("recommended_supply")),
                    "attention_level": m.get("attention_level") if isinstance(m.get("attention_level"), str) else None})
    return out


@register(name="local_sale", title="Локальность продаж по кластерам", group="stocks", kind="history",
          schedule="daily", order=51, tables=["hist_local_sale"])
def run_local(ctx):
    skus = [r["sku"] for r in db.rows("SELECT DISTINCT sku FROM dim_sku WHERE shop=?", (ctx.code,))]
    if not skus:
        return 0
    have = db.rows("SELECT 1 FROM hist_local_sale WHERE shop=? LIMIT 1", (ctx.code,))
    today = date.fromisoformat(ctx.date_msk)
    days = 3 if have else LOCAL_FIRST_DAYS       # Озон досчитывает доставку несколько дней
    n = 0
    for k in range(days, 0, -1):
        day = (today - timedelta(days=k)).isoformat()
        for part in chunks(skus, 100):
            offset = 0
            while True:
                r = ctx.seller.post("/v1/analytics/local-sale/items-clusters/info", {
                    "filter": {"period": {"from": day, "to": day}, "skus": [str(s) for s in part],
                               "delivery_schema": "ALL"}, "limit": 1000, "offset": offset})
                items = r.get("items") or []
                n += db.upsert("hist_local_sale", parse_local(ctx.code, items, day))
                offset += len(items)
                if not items or offset >= int(r.get("total") or 0):
                    break
    return n
