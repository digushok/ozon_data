"""Аналитика продаж по SKU и дням: /v1/analytics/data (как «Аналитика → Продажи моих товаров» в ЛК).

Не чаще 1 запроса в минуту (ограничитель в клиенте), до 1000 строк за запрос.
Без Premium Plus/Pro доступны только «заказано на сумму» и «заказано, шт» за последние 3 месяца.
Первый раз (и один раз после обновления) догружается год — или 3 месяца без подписки, — чтобы «ДРР общий»
считался по всей догруженной рекламе. Озон отдаёт 1000 строк в минуту, поэтому это может идти долго.
"""
import logging
from datetime import date, timedelta

from .. import db
from ..http import ApiError
from . import register
from .util import step
from .ads import deep_done, mark_deep

log = logging.getLogger("ozondata.analytics")
DEEP_DAYS = 364
BASIC_DAYS = 89
SHORT_DAYS = 3         # ежечасный сбор: сегодня и 3 дня назад — один запрос; остальные дни сверяет ежедневный сбор

BASIC = ["revenue", "ordered_units"]
PREMIUM = BASIC + ["hits_view_search", "hits_view_pdp", "hits_view", "hits_tocart_search", "hits_tocart_pdp",
                   "hits_tocart", "session_view", "conv_tocart", "returns", "cancellations", "delivered_units",
                   "position_category"]   # 14 — максимум за запрос
PAGE = 1000


def parse(shop, data, metrics, excluded=()):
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
        if sku in excluded:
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
    floor = (today - timedelta(days=BASIC_DAYS)).isoformat() if metrics is BASIC else None   # без подписки
    deep = not ctx.extra.get("date_from") and not deep_done(ctx.code, "analytics")
    if ctx.extra.get("date_from"):
        d_from = ctx.extra["date_from"]
    elif deep:
        d_from = (today - timedelta(days=DEEP_DAYS)).isoformat()
    else:
        days = int(ctx.settings["history_days"])
        d_from = (today - timedelta(days=min(days, SHORT_DAYS) if ctx.extra.get("short") else days)).isoformat()
    if floor:
        d_from = max(d_from, floor)
    try:
        n = _load(ctx, metrics, d_from, today.isoformat())
    except ApiError as e:
        # год Озон не отдал (например, подписка закончилась) — берём 3 месяца, как без подписки
        if not deep or e.no_access or d_from >= (today - timedelta(days=BASIC_DAYS)).isoformat():
            raise
        log.warning("%s: аналитика за год не отдалась (%s) — беру 3 месяца", ctx.code, e)
        d_from = (today - timedelta(days=BASIC_DAYS)).isoformat()
        n = _load(ctx, metrics, d_from, today.isoformat())
    if deep:
        mark_deep(ctx.code, "analytics", d_from)
        ctx.extra["mart_from"] = min(d_from, ctx.extra.get("mart_from") or d_from)
    return n


def _load(ctx, metrics, d_from, d_to):
    from .. import rfbs
    ex = rfbs.skus(ctx.code)
    n, offset = 0, 0
    while True:
        r = ctx.seller.post("/v1/analytics/data", {
            "date_from": d_from, "date_to": d_to, "dimension": ["sku", "day"],
            "metrics": metrics, "limit": PAGE, "offset": offset,
            "sort": [{"key": "revenue", "order": "DESC"}]})
        data = (r.get("result") or {}).get("data") or []
        n += db.upsert("hist_analytics_sku_day", parse(ctx.code, data, metrics, ex))
        if len(data) < PAGE:
            break
        offset += PAGE
        step(ctx, None, None, "загружено %s строк" % format(offset, ",").replace(",", " "))
        if offset % 10000 == 0:
            log.info("%s: аналитика продаж — загружено %d строк", ctx.code, offset)
    return n
