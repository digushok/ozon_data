"""Товары и SKU: /v3/product/list → /v3/product/info/list. Раз в день."""
from .. import db
from . import register
from .util import chunks, flag, intv, num


def list_product_ids(client):
    """Все товары кроме архивных (у v3 нет фильтра «архив») — постранично по last_id."""
    out, last_id = [], ""
    while True:
        r = client.post("/v3/product/list", {"filter": {"visibility": "ALL"}, "last_id": last_id, "limit": 1000})
        res = r.get("result") or {}
        items = res.get("items") or []
        out.extend(items)
        last_id = res.get("last_id") or ""
        if not items or not last_id or len(items) < 1000:
            break
    return out


def parse_product_info(shop, items):
    """Ответ /v3/product/info/list → строки dim_product и dim_sku."""
    products, skus = [], []
    for it in items:
        pid = intv(it.get("id"))
        sku = intv(it.get("sku"))
        st = it.get("statuses") or {}
        vis = it.get("visibility_details") or {}
        model = it.get("model_info") or {}
        products.append({
            "shop": shop, "product_id": pid, "sku": sku, "offer_id": it.get("offer_id"),
            "name": it.get("name"),
            "barcode": ",".join(it.get("barcodes") or []) or None,
            "description_category_id": intv(it.get("description_category_id")),
            "type_id": intv(it.get("type_id")),
            "model_id": intv(model.get("model_id")),
            "created_at": it.get("created_at"), "updated_at": it.get("updated_at"),
            "is_archived": 1 if (it.get("is_archived") or it.get("is_autoarchived")) else 0,
            "is_discounted": flag(it.get("is_discounted")),
            "is_super": flag(it.get("is_super")),
            "status": st.get("status_name") or st.get("status"),
            "moderate_status": st.get("moderate_status"),
            "visible": 1 if (vis.get("has_price") and vis.get("has_stock")) else 0,
            "vat": it.get("vat"),
            "volume_weight": num(it.get("volume_weight")),
        })
        seen = set()
        for src in it.get("sources") or []:
            s = intv(src.get("sku"))
            if s and s not in seen:
                seen.add(s)
                skus.append({"shop": shop, "sku": s, "product_id": pid, "offer_id": it.get("offer_id"),
                             "source": src.get("source")})
        if sku and sku not in seen:
            skus.append({"shop": shop, "sku": sku, "product_id": pid, "offer_id": it.get("offer_id"),
                         "source": None})
    return products, skus


@register(name="products", title="Товары и SKU", group="products", kind="snapshot", schedule="daily",
          order=10, tables=["dim_product", "dim_sku", "sku_groups"])
def run(ctx):
    ids = [intv(x.get("product_id")) for x in list_product_ids(ctx.seller)]
    ids = [i for i in ids if i]
    n = 0
    for part in chunks(ids, 1000):
        r = ctx.seller.post("/v3/product/info/list", {"product_id": [str(i) for i in part]})
        products, skus = parse_product_info(ctx.code, r.get("items") or [])
        n += db.upsert("dim_product", products)
        db.upsert("dim_sku", skus)
    from .. import groups
    groups.refresh_auto(ctx.code)
    return n
