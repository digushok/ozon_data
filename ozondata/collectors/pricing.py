"""Стратегии ценообразования Озона по товарам — раз в день.

/v1/pricing-strategy/list          — стратегии магазина: тип (MIN_EXT_PRICE — системная, COMP_PRICE — своя),
                                     название, включена ли, когда меняли;
/v1/pricing-strategy/products/list — товары каждой стратегии (product_id).

Таблица snap_pricing_strategy: строка на товар, который в стратегии. Товар без строки в день, когда сбор прошёл,
стратегии не имеет — витрина пишет pricing_strategy = none. Если Озон не даёт методы (нет прав) — статус skipped.
"""
from .. import db
from . import register
from .util import ahead, flag, intv

# /v1/pricing-strategy/list: документация пишет «limit от 1 до 50», но Озон 10.12.2026 на 50 вернул 400
# «invalid Limit: value must be inside range (0, 50)» — граница не включается. Берём 20 (пример Озона) и листаем.
PAGE = 20


def parse(shop, date_msk, strategy, product_ids, sku_by_product):
    out = []
    for pid in product_ids:
        pid = intv(pid)
        if not pid:
            continue
        out.append({"shop": shop, "date_msk": date_msk, "product_id": pid, "sku": sku_by_product.get(pid),
                    "strategy_id": str(strategy.get("id") or ""), "strategy_name": strategy.get("name"),
                    "strategy_type": strategy.get("type"), "enabled": flag(strategy.get("enabled")),
                    "strategy_updated_at": strategy.get("updated_at")})
    return out


def strategies(ctx):
    out, page = [], 1
    while True:
        r = ctx.seller.post("/v1/pricing-strategy/list", {"page": page, "limit": PAGE})
        items = r.get("strategies") or []
        out += items
        total = intv(r.get("total")) or 0
        if not items or len(items) < PAGE or len(out) >= total:
            return out
        page += 1


@register(name="pricing_strategy", title="Стратегии ценообразования Озона", group="prices", kind="snapshot",
          schedule="daily", order=66, tables=["snap_pricing_strategy"])
def run(ctx):
    from .. import rfbs
    sku_by_product = {x["product_id"]: x["sku"] for x in db.rows(
        "SELECT product_id, sku FROM dim_product WHERE shop=?", (ctx.code,))}
    rows = {}

    def products(st):
        r = ctx.seller.post("/v1/pricing-strategy/products/list", {"strategy_id": st["id"]})
        yield st, (r.get("result") or {}).get("product_id") or []

    sources = [lambda st=s: products(st) for s in strategies(ctx) if s.get("id")]
    for st, ids in ahead(ctx, sources, width=3, ordered=True):
        for x in parse(ctx.code, ctx.date_msk, st, ids, sku_by_product):
            # товар может оказаться в двух стратегиях (одна выключена) — включённая важнее
            have = rows.get(x["product_id"])
            if have is None or (x["enabled"] and not have["enabled"]):
                rows[x["product_id"]] = x
    # снимок за сегодня — целиком заново: товар убрали из стратегии днём — его строки быть не должно
    c = db.connect()
    with db.transaction(c):
        c.execute("DELETE FROM snap_pricing_strategy WHERE shop=? AND date_msk=?", (ctx.code, ctx.date_msk))
        return db.upsert("snap_pricing_strategy", rfbs.keep(ctx.code, list(rows.values()), "product_id"))
