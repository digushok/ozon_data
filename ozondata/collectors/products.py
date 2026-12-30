"""Товары и SKU: /v3/product/list → /v3/product/info/list. Раз в день.
Справочник категорий (/v1/description-category/tree) — когда у товаров появился незнакомый тип."""
import logging

from .. import db
from ..http import ApiError
from . import register
from .util import chunks, flag, intv, num, post_batches

log = logging.getLogger("ozondata.products")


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
        stock = {"fbo": 0, "fbs": 0, "rfbs": 0}
        for x in (it.get("stocks") or {}).get("stocks") or []:
            src = str(x.get("source") or x.get("type") or "").lower()
            if src in stock:
                stock[src] += intv(x.get("present")) or 0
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
            "stock_fbo": stock["fbo"], "stock_fbs": stock["fbs"], "stock_rfbs": stock["rfbs"],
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


def flatten_tree(nodes, parent=None, out=None):
    """Дерево /v1/description-category/tree → строки dim_category (тип товара + его категория)."""
    out = [] if out is None else out
    for n in nodes or []:
        if n.get("type_id"):
            if parent:
                out.append({"description_category_id": parent[0], "category_name": parent[1],
                            "type_id": intv(n["type_id"]), "type_name": n.get("type_name")})
            continue
        cat = (intv(n.get("description_category_id")), n.get("category_name"))
        flatten_tree(n.get("children"), cat if cat[0] else parent, out)
    return out


def load_categories(client, shop):
    """Справочник категорий — только если у товаров есть тип, которого в нём нет (дерево большое)."""
    missing = db.rows("""SELECT 1 FROM dim_product p WHERE p.shop=? AND p.type_id IS NOT NULL AND NOT EXISTS (
                           SELECT 1 FROM dim_category c WHERE c.description_category_id=p.description_category_id
                           AND c.type_id=p.type_id) LIMIT 1""", (shop,))
    if not missing:
        return 0
    r = client.post("/v1/description-category/tree", {"language": "DEFAULT"})
    return db.upsert("dim_category", flatten_tree(r.get("result") or []))


def load_sold_archived(ctx):
    """Архивные карточки, по которым были заказы. /v3/product/list с visibility ALL архив не отдаёт («все, кроме
    архивных»), поэтому старые партии (например «1микро128») оставались без товара и без группы. /v3/product/info/list
    по SKU отдаёт и архивные — запрашиваем только SKU из заказов, которых нет в справочнике."""
    # Проверка по одному разу на SKU, даже если у него тысячи заказов.
    miss = [s for s, in db.tuples("""SELECT sku FROM (
                       SELECT DISTINCT sku FROM hist_posting_item WHERE shop=? AND sku IS NOT NULL
                   ) i WHERE NOT EXISTS (SELECT 1 FROM dim_sku s WHERE s.shop=? AND s.sku=i.sku)""",
                                 (ctx.code, ctx.code))]
    n = 0
    for r in post_batches(ctx, "/v3/product/info/list", chunks(miss, 1000), "sku"):
        products, skus = parse_product_info(ctx.code, r.get("items") or [])
        n += db.upsert("dim_product", products)
        db.upsert("dim_sku", skus)
    if miss:
        log.info("%s: архивных карточек из заказов — %d из %d", ctx.code, n, len(miss))
    return n


@register(name="products", title="Товары и SKU", group="products", kind="snapshot", schedule="daily",
          order=10, tables=["dim_product", "dim_sku", "sku_groups", "dim_category"])
def run(ctx):
    ids = [intv(x.get("product_id")) for x in list_product_ids(ctx.seller)]
    ids = [i for i in ids if i]
    n = 0
    for r in post_batches(ctx, "/v3/product/info/list", chunks(ids, 1000), "product_id"):
        products, skus = parse_product_info(ctx.code, r.get("items") or [])
        n += db.upsert("dim_product", products)
        db.upsert("dim_sku", skus)
    n += load_sold_archived(ctx)
    try:
        load_categories(ctx.seller, ctx.code)
    except ApiError as e:     # без названий категорий группы всё равно не смешают типы (по ID)
        log.warning("%s: справочник категорий: %s", ctx.code, e)
    from .. import groups, rfbs
    rfbs.refresh(ctx.code)
    groups.refresh_auto(ctx.code)
    return n
