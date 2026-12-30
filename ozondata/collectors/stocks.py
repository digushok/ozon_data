"""Остатки по кластерам и локальность продаж — раз в день.

/v1/analytics/stocks — остатки FBO в реальном времени по кластерам и складам: доступно к продаже, в пути,
                       среднесуточные продажи за 28 дней, на сколько дней хватит, статус ликвидности;
/v1/analytics/local-sale/items-clusters/info — индекс локальных продаж товара по кластерам доставки
                       и переплата за нелокальную доставку: за каждый день (первый сбор — 14 дней).
"""
import logging
from datetime import date, timedelta

from .. import config, db, rfbs, stockflow
from . import register
from .util import ahead, chunks, intv, num, step

LOCAL_FIRST_DAYS = 14
_asked = {}              # (база, магазин, SKU) → когда последний раз спросили остаток, UTC (fresh.stocks_at)
log = logging.getLogger("ozondata.stocks")


def asked_at(shop, sku):
    return _asked.get((config.DB_PATH, shop, sku))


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


RECHECK_DAYS = 14        # SKU с заказами FBO за столько дней или с остатком FBO по карточке — «должен быть в ответе»
RECHECK_CHUNK = 10
CHUNK = 100              # SKU в одном запросе (больше Озон не принимает)


def fresh_only(ctx, skus):
    """Просьба соседней программы только о своих товарах (extra skus): их и спрашиваем — одним запросом. Пока за
    сегодня нет полного снимка — None: неполный снимок выглядел бы нулевым остатком у остальных."""
    want = {intv(s) for s in ctx.extra.get("skus") or []} if ctx.extra.get("fresh") else set()
    want = sorted(want & set(skus))
    if not want or not db.rows("SELECT 1 FROM snap_stock_cluster WHERE shop=? AND date_msk=? LIMIT 1",
                               (ctx.code, ctx.date_msk)):
        return None
    return want


def expected_skus(shop, today):
    """SKU, по которым Озон точно должен вернуть строки остатков: остаток FBO по карточке (/v3/product/info/list)
    или заказы FBO за RECHECK_DAYS дней."""
    since = (date.fromisoformat(today) - timedelta(days=RECHECK_DAYS)).isoformat()
    out = {r["sku"] for r in db.rows("""SELECT s.sku FROM dim_sku s JOIN dim_product p ON p.shop=s.shop AND
                                        p.product_id=s.product_id WHERE s.shop=? AND COALESCE(p.stock_fbo,0)>0""",
                                     (shop,))}
    out |= {r["sku"] for r in db.rows("""SELECT DISTINCT sku FROM hist_posting_item WHERE shop=? AND scheme='FBO'
                                         AND date_msk>=?""", (shop, since))}
    return out


@register(name="stocks_cluster", title="Остатки по кластерам", group="stocks", kind="snapshot",
          schedule="daily", order=50, tables=["snap_stock_cluster"])
def run_stocks(ctx):
    """Снимок пишется только целиком (1.15.1). Раньше каждая сотня SKU записывалась сразу: если запрос посередине
    падал, в базе оставался неполный снимок за день — у SKU, до которых очередь не дошла (новые карточки — в конце
    списка), остаток выглядел как 0, и «Поставки» считали партию распроданной. Теперь: все запросы → проверка, что
    у каждого SKU с остатком по карточке или с заказами есть строки (нет — переспросить мелкими порциями) → старый
    снимок этого дня заменяется новым. Упал запрос — за день ничего не пишется, остаётся прошлый полный снимок."""
    skus = rfbs.live_skus(ctx.code, ctx.date_msk)
    only = fresh_only(ctx, skus)
    if only:
        skus = only
    rows = []
    at = config.iso(config.now_utc())        # не начало сбора: до остатков очередь доходит через минуты (2.6.0)
    for part in chunks(skus, CHUNK):
        r = ctx.seller.post("/v1/analytics/stocks", {"skus": [str(s) for s in part]})
        rows += parse_stocks(ctx.code, r.get("items") or [], ctx.date_msk, at)
    got = {x["sku"] for x in rows}
    expected = expected_skus(ctx.code, ctx.date_msk)
    miss = sorted((expected & set(skus)) - got)
    if miss:
        for part in chunks(miss, RECHECK_CHUNK):
            r = ctx.seller.post("/v1/analytics/stocks", {"skus": [str(s) for s in part]})
            rows += parse_stocks(ctx.code, r.get("items") or [], ctx.date_msk, at)
        still = sorted(set(miss) - {x["sku"] for x in rows})
        log.warning("%s: остатки — Озон не вернул %d SKU в общем запросе, переспросили; без строк осталось %d%s",
                    ctx.code, len(miss), len(still), (": " + ", ".join(map(str, still[:20]))) if still else "")
    # просьба по отдельным товарам: меняются только те, по которым Озон ответил; молчит о товаре с остатком или
    # заказами — прежние строки остаются
    drop = sorted({x["sku"] for x in rows} | (set(only) - expected)) if only else None
    asked = {(config.DB_PATH, ctx.code, s): at
             for s in set(skus) | {intv(x) for x in ctx.extra.get("skus") or []}}
    if not rows and not drop:
        _asked.update(asked)
        return 0
    c = db.connect()
    with db.transaction(c):         # удаление и запись вместе: сосед не должен застать день без остатков
        if drop is None:
            c.execute("DELETE FROM snap_stock_cluster WHERE shop=? AND date_msk=?", (ctx.code, ctx.date_msk))
        for part in chunks(drop or [], 500):
            c.execute("DELETE FROM snap_stock_cluster WHERE shop=? AND date_msk=? AND sku IN (%s)"
                      % ",".join("?" * len(part)), (ctx.code, ctx.date_msk, *part))
        n = db.upsert("snap_stock_cluster", rows)
    stockflow.sync(ctx.code)
    _asked.update(asked)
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
    skus = rfbs.live_skus(ctx.code, ctx.date_msk)
    if not skus:
        return 0
    have = db.rows("SELECT 1 FROM hist_local_sale WHERE shop=? LIMIT 1", (ctx.code,))
    today = date.fromisoformat(ctx.date_msk)
    days = 3 if have else LOCAL_FIRST_DAYS       # Озон досчитывает доставку несколько дней
    n = 0
    batches = [[str(s) for s in part] for part in chunks(skus, 100)]

    def pages(k, day):
        for part in batches:
            offset = 0
            while True:
                r = ctx.seller.post("/v1/analytics/local-sale/items-clusters/info", {
                    "filter": {"period": {"from": day, "to": day}, "skus": part,
                               "delivery_schema": "ALL"}, "limit": 1000, "offset": offset})
                items = r.get("items") or []
                yield k, day, items
                offset += len(items)
                if not items or offset >= int(r.get("total") or 0):
                    break

    dates = [(today - timedelta(days=k)).isoformat() for k in range(days, 0, -1)]
    sources = [lambda k=k, day=d: pages(k, day) for k, d in enumerate(dates)]
    for k, day, items in ahead(ctx, sources, width=3, ordered=True):
        step(ctx, k, days, "продажи по кластерам за %s" % day)
        n += db.upsert("hist_local_sale", parse_local(ctx.code, items, day))
    return n
