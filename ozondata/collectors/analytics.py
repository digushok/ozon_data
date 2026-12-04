"""Аналитика продаж по SKU и дням: /v1/analytics/data (как «Аналитика → Продажи моих товаров» в ЛК).

Не чаще 1 запроса в минуту (ограничитель в клиенте), до 1000 строк за запрос.
Без Premium Plus/Pro доступны только «заказано на сумму» и «заказано, шт» за последние 3 месяца.
"""
from datetime import date, timedelta

from .. import db
from . import register

BASIC = ["revenue", "ordered_units"]
PREMIUM = BASIC + ["hits_view_search", "hits_view_pdp", "hits_view", "hits_tocart_search", "hits_tocart_pdp",
                   "hits_tocart", "session_view", "conv_tocart", "returns", "cancellations", "delivered_units",
                   "position_category"]   # 14 — максимум за запрос
PAGE = 1000


def parse(shop, data, metrics):
    out = []
    for row in data:
        dims = row.get("dimensions") or []
        vals = row.get("metrics") or []
        if len(dims) < 2:
            continue
        try:
            sku = int(dims[0].get("id"))
        except (TypeError, ValueError):
            continue
        r = {"shop": shop, "sku": sku, "date_msk": str(dims[1].get("id"))[:10], "name": dims[0].get("name")}
        for m, v in zip(metrics, vals):
            r[m] = v
        out.append(r)
    return out


@register(name="analytics", title="Аналитика продаж по SKU и дням", group="analytics", kind="history",
          schedule="daily", order=40, tables=["hist_analytics_sku_day"])
def run(ctx):
    caps = ctx.shop.get("caps") or {}
    metrics = PREMIUM if (caps.get("analytics_full") or caps.get("premium_plus") or caps.get("premium_pro")) else BASIC
    today = date.fromisoformat(ctx.date_msk)
    d_from = ctx.extra.get("date_from") or (today - timedelta(days=int(ctx.settings["history_days"]))).isoformat()
    if metrics is BASIC:   # без подписки — не глубже 3 месяцев
        d_from = max(d_from, (today - timedelta(days=89)).isoformat())
    n, offset = 0, 0
    while True:
        r = ctx.seller.post("/v1/analytics/data", {
            "date_from": d_from, "date_to": today.isoformat(), "dimension": ["sku", "day"],
            "metrics": metrics, "limit": PAGE, "offset": offset,
            "sort": [{"key": "revenue", "order": "DESC"}]})
        data = (r.get("result") or {}).get("data") or []
        n += db.upsert("hist_analytics_sku_day", parse(ctx.code, data, metrics))
        if len(data) < PAGE:
            break
        offset += PAGE
    return n
