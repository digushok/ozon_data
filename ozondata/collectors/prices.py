"""Снимки цен и индекса цен. Слоты каждые N часов (по умолчанию 3).

/v5/product/info/prices — цена продавца, зачёркнутая, минимальная, с акциями продавца, индексы цен.
/v1/product/prices/details — только Premium Pro: цена покупателя и скидка за счёт Ozon.
"""
from .. import db
from . import register
from .util import chunks, dumps, flag, intv, money, num, post_batches


def parse_prices(shop, items, slot, snapshot_at, date_msk, sku_by_product=None):
    sku_by_product = sku_by_product or {}
    out = []
    for it in items:
        p = it.get("price") or {}
        com = it.get("commissions") or {}
        mk = it.get("marketing_actions") or {}
        acts = mk.get("actions") or []
        idx = it.get("price_indexes") or {}

        def ix(name):
            d = idx.get(name) or {}
            return (num(d.get("price_index_value")), d.get("price_index_color"),
                    num(d.get("min_price_in_seller") if d.get("min_price_in_seller") not in (None, "")
                        else d.get("min_price")))

        oz, ex, sf = ix("ozon_index_data"), ix("external_index_data"), ix("self_marketplaces_index_data")
        pid = intv(it.get("product_id"))
        out.append({
            "shop": shop, "slot": slot, "snapshot_at": snapshot_at, "date_msk": date_msk,
            "product_id": pid, "sku": sku_by_product.get(pid), "offer_id": it.get("offer_id"),
            "price": num(p.get("price")), "old_price": num(p.get("old_price")),
            "min_price": num(p.get("min_price")),
            "marketing_seller_price": num(p.get("marketing_seller_price")),
            "net_price": num(p.get("net_price")), "retail_price": num(p.get("retail_price")),
            "currency": p.get("currency_code"),
            "auto_action_enabled": flag(p.get("auto_action_enabled")),
            "auto_add_to_actions_enabled": flag(p.get("auto_add_to_ozon_actions_list_enabled")),
            "ozon_actions_exist": flag(mk.get("ozon_actions_exist")),
            "seller_actions_count": len(acts),
            "seller_actions_json": dumps(acts),
            "color_index": idx.get("color_index"),
            "idx_ozon_value": oz[0], "idx_ozon_color": oz[1], "idx_ozon_min_price": oz[2],
            "idx_external_value": ex[0], "idx_external_color": ex[1], "idx_external_min_price": ex[2],
            "idx_self_value": sf[0], "idx_self_color": sf[1], "idx_self_min_price": sf[2],
            "sales_percent_fbo": num(com.get("sales_percent_fbo")),
            "fbo_deliv_to_customer": num(com.get("fbo_deliv_to_customer_amount")),
            "fbo_direct_flow_min": num(com.get("fbo_direct_flow_trans_min_amount")),
            "fbo_direct_flow_max": num(com.get("fbo_direct_flow_trans_max_amount")),
            "fbo_return_flow": num(com.get("fbo_return_flow_amount")),
            "acquiring": num(it.get("acquiring")),
            "volume_weight": num(it.get("volume_weight")),
        })
    return out


def parse_price_details(shop, prices, slot, snapshot_at, date_msk):
    out = []
    for it in prices:
        cp, pr = money(it.get("customer_price")), money(it.get("price"))
        idx = it.get("price_indexes") or []
        first = idx[0] if idx else {}
        ext = first.get("external_index_data") or {}
        self_ = first.get("self_index_data") or {}
        wb = (it.get("weight_index") or [{}])
        wb = wb[0] if wb else {}
        wbmin = wb.get("self_wb_min_competitor_price")
        if isinstance(wbmin, list):
            wbmin = wbmin[0] if wbmin else None
        out.append({
            "shop": shop, "slot": slot, "snapshot_at": snapshot_at, "date_msk": date_msk,
            "sku": intv(it.get("sku")), "offer_id": it.get("offer_id"),
            "customer_price": cp, "price": pr,
            "ozon_discount_percent": num(it.get("discount_percent")),
            "buyer_to_seller_ratio": round(cp / pr, 6) if cp and pr else None,
            "external_min_price": money(ext.get("min_price")),
            "external_price_index": num(ext.get("price_index")),
            "external_url": ext.get("url"),
            "self_min_price": money(self_.get("min_price")),
            "self_price_index": num(self_.get("price_index")),
            "wb_index": num(wb.get("self_wb_index")),
            "wb_min_price": money(wbmin),
            "indexes_json": dumps({"price_indexes": idx, "weight_index": it.get("weight_index")}),
        })
    return out


def _sku_map(shop):
    return {r["product_id"]: r["sku"] for r in db.rows(
        "SELECT product_id, sku FROM dim_product WHERE shop=?", (shop,))}


def _fill_new_products(ctx, items, skus):
    """Новая партия появилась днём — подтянуть её SKU, не дожидаясь ежедневного сбора товаров."""
    new = [intv(it.get("product_id")) for it in items if intv(it.get("product_id")) not in skus]
    new = [p for p in new if p]
    if not new:
        return
    from .products import parse_product_info
    from .. import groups
    for r in post_batches(ctx, "/v3/product/info/list", chunks(new, 1000), "product_id"):
        products, sku_rows = parse_product_info(ctx.code, r.get("items") or [])
        db.upsert("dim_product", products)
        db.upsert("dim_sku", sku_rows)
        for p in products:
            skus[p["product_id"]] = p["sku"]
    groups.refresh_auto(ctx.code)


def _keep_first_seen(old, rows):
    """Повторный снимок в том же слоте (просьба «Цен»): цена не изменилась — время остаётся прежним, чтобы оно
    означало, когда эту цену увидели впервые. Изменилась — новое время."""
    cols = ("price", "marketing_seller_price")
    for r in rows:
        o = old.get(r["product_id"])
        if o and o["snapshot_at"] and all(o[c] == r[c] for c in cols):
            r["snapshot_at"] = o["snapshot_at"]
        old[r["product_id"]] = {c: r[c] for c in ("snapshot_at", *cols)}
    return rows


@register(name="prices", title="Цены и индекс цен", group="prices", kind="snapshot", schedule="prices",
          order=20, tables=["snap_price"])
def run(ctx):
    from .. import rfbs
    skus = _sku_map(ctx.code)
    old = None
    if ctx.extra.get("fresh"):
        old = {r["product_id"]: r for r in db.stream(
            "SELECT product_id, snapshot_at, price, marketing_seller_price FROM snap_price WHERE shop=? AND slot=?",
            (ctx.code, ctx.slot))}
    n, cursor = 0, ""
    while True:
        r = ctx.seller.post("/v5/product/info/prices",
                            {"cursor": cursor, "filter": {"visibility": "ALL"}, "limit": 1000})
        items = r.get("items") or []
        _fill_new_products(ctx, items, skus)
        rows = rfbs.keep(ctx.code, parse_prices(ctx.code, items, ctx.slot, ctx.snapshot_at, ctx.date_msk, skus),
                         "product_id")
        n += db.upsert("snap_price", _keep_first_seen(old, rows) if old is not None else rows)
        cursor = r.get("cursor") or ""
        if not items or not cursor:
            break
    return n


@register(name="price_details", title="Цена покупателя и скидка Ozon (Premium Pro)", group="prices",
          kind="snapshot", schedule="prices", needs="premium_pro", order=21, tables=["snap_price_details"])
def run_details(ctx):
    from .. import rfbs
    skus = rfbs.active_skus(ctx.code, "SELECT sku FROM dim_product WHERE shop=? AND sku IS NOT NULL AND is_archived=0")
    if not skus:
        skus = rfbs.active_skus(ctx.code, "SELECT DISTINCT sku FROM snap_price WHERE shop=? AND sku IS NOT NULL")
    n = 0
    for r in post_batches(ctx, "/v1/product/prices/details", chunks(skus, 1000)):
        n += db.upsert("snap_price_details",
                       parse_price_details(ctx.code, r.get("prices") or [], ctx.slot, ctx.snapshot_at, ctx.date_msk))
    return n
