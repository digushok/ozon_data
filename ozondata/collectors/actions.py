"""Акции Озона и участие в них товаров — раз в день.

/v1/actions — все доступные акции Озона: тип, даты, скидка, участвуете ли и сколько товаров;
/v2/actions/products — товары в акциях, где вы участвуете: цена по акции, максимальная цена для акции,
                       бустинг (текущий, минимальный и максимальный) и границы цены эластичного бустинга. Скидка покупателю во многом зависит от того, в каких акциях товар.
"""
from .. import db
from . import register
from .util import ahead, flag, intv, money, num


def _price(v):
    """Цена из /v2/actions/products: {"amount": "62", "currency": "RUB"} или число (старый формат) → ₽."""
    return money(v) if isinstance(v, dict) else num(v)


def parse_actions(shop, items, date_msk):
    return [{"shop": shop, "date_msk": date_msk, "action_id": intv(a.get("id")), "title": a.get("title"),
             "action_type": a.get("action_type"), "date_start": a.get("date_start"), "date_end": a.get("date_end"),
             "freeze_date": a.get("freeze_date") or None, "is_participating": flag(a.get("is_participating")),
             "participating_products_count": intv(a.get("participating_products_count")),
             "potential_products_count": intv(a.get("potential_products_count")),
             "discount_type": a.get("discount_type"), "discount_value": num(a.get("discount_value")),
             "is_voucher_action": flag(a.get("is_voucher_action")), "with_targeting": flag(a.get("with_targeting"))}
            for a in items if intv(a.get("id"))]


def parse_action_products(shop, action_id, items, date_msk, sku_by_product):
    out = []
    for p in items:
        pid = intv(p.get("id"))
        if not pid:
            continue
        out.append({"shop": shop, "date_msk": date_msk, "action_id": action_id, "product_id": pid,
                    "sku": sku_by_product.get(pid), "action_price": money(p.get("action_price")),
                    "price": money(p.get("price")), "max_action_price": money(p.get("max_action_price")),
                    "marketplace_seller_price": money(p.get("marketplace_seller_price")),
                    "min_seller_price": money(p.get("min_seller_price")),
                    "current_boost": num(p.get("current_boost")), "add_mode": p.get("add_mode"),
                    "is_quarantined": flag(p.get("is_quarantined")), "stock": intv(p.get("stock")),
                    "min_boost": num(p.get("min_boost")), "max_boost": num(p.get("max_boost")),
                    "price_min_elastic": _price(p.get("price_min_elastic")),
                    "price_max_elastic": _price(p.get("price_max_elastic"))})
    return out


@register(name="ozon_actions", title="Акции Озона и товары в них", group="actions", kind="snapshot",
          schedule="daily", order=65, tables=["snap_action", "snap_action_product"])
def run(ctx):
    r = ctx.seller.get("/v1/actions")
    acts = parse_actions(ctx.code, r.get("result") or [], ctx.date_msk)
    n = db.upsert("snap_action", acts)
    from .. import rfbs
    ex = rfbs.product_ids(ctx.code)
    sku_by_product = {x["product_id"]: x["sku"] for x in db.rows(
        "SELECT product_id, sku FROM dim_product WHERE shop=?", (ctx.code,))}

    def pages(action_id):
        last = ""
        while True:
            p = ctx.seller.post("/v2/actions/products", {"action_id": action_id, "limit": 100, "last_id": last})
            items = p.get("products") or []
            yield action_id, items
            last = p.get("last_id") or ""
            if not items or not last:
                break

    sources = [lambda aid=a["action_id"]: pages(aid) for a in acts
               if a["is_participating"] or a["participating_products_count"]]
    for aid, items in ahead(ctx, sources, width=3, ordered=True):
        n += db.upsert("snap_action_product", rfbs.keep(
            ctx.code, parse_action_products(ctx.code, aid, items, ctx.date_msk, sku_by_product),
            "product_id", excluded=ex))
    return n
