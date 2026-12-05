"""Отправления по схемам торговли (FBO / FBS / rFBS): какие товары и когда заказывали.

Собираются только схемы, выбранные в «Настройках» (по умолчанию — только FBO).
Первый сбор по схеме — за последний год (Озон отдаёт не больше года за запрос),
дальше каждый день — последние history_days дней.
По этой таблице «Аналитика» показывает только товары, которые хоть раз продавались по выбранным схемам.
"""
from datetime import date, timedelta

from .. import config, db
from ..perfreport import ru_date
from . import register
from .util import intv, money

SCHEMES = ("FBO", "FBS", "rFBS")
PAGE = 100


def selected_schemes(settings=None):
    s = (settings or config.settings()).get("schemes") or ["FBO"]
    return [x for x in SCHEMES if x in s] or ["FBO"]


def fbs_scheme(posting):
    """rFBS — доставка силами продавца или сторонней службой, FBS — службой Озона."""
    t = (posting.get("tpl_integration_type") or "ozon").lower()
    return "FBS" if t == "ozon" else "rFBS"


def parse(shop, postings, scheme_of):
    out = []
    for p in postings:
        scheme = scheme_of(p)
        created = p.get("created_at") or p.get("in_process_at")
        for it in p.get("products") or []:
            sku = intv(it.get("sku"))
            if not sku:
                continue
            out.append({"shop": shop, "scheme": scheme, "posting_number": p.get("posting_number"),
                        "order_number": p.get("order_number"), "sku": sku, "offer_id": it.get("offer_id"),
                        "name": it.get("name"), "created_at": created, "date_msk": ru_date(created),
                        "status": p.get("status"), "quantity": it.get("quantity"), "price": money(it.get("price"))})
    return out


def _period(ctx, scheme_list):
    to = config.now_utc()
    have = db.rows("SELECT 1 FROM hist_posting_item WHERE shop=? AND scheme IN (%s) LIMIT 1"
                   % ",".join("?" * len(scheme_list)), [ctx.code] + list(scheme_list))
    if ctx.extra.get("date_from"):
        days = (to.date() - date.fromisoformat(ctx.extra["date_from"][:10])).days + 1
    elif have:
        days = int(ctx.settings["history_days"]) + 1
    else:
        days = 364          # первый сбор — «хоть раз продавался» за последний год
    since = to - timedelta(days=min(days, 364))
    return since.strftime("%Y-%m-%dT%H:%M:%SZ"), to.strftime("%Y-%m-%dT%H:%M:%SZ")


def _pages(ctx, path, since, to):
    cursor = ""
    while True:
        r = ctx.seller.post(path, {"cursor": cursor, "filter": {"since": since, "to": to}, "limit": PAGE,
                                   "sort_dir": "ASC"})
        yield r.get("postings") or []
        cursor = r.get("cursor") or ""
        if not r.get("has_next") or not cursor:
            break


@register(name="postings", title="Заказы по схемам FBO / FBS / rFBS", group="orders", kind="history",
          schedule="daily", order=30, tables=["hist_posting_item"])
def run(ctx):
    schemes = selected_schemes(ctx.settings)
    n = 0
    if "FBO" in schemes:
        since, to = _period(ctx, ["FBO"])
        for part in _pages(ctx, "/v3/posting/fbo/list", since, to):
            n += db.upsert("hist_posting_item", parse(ctx.code, part, lambda p: "FBO"))
    fbs_kinds = [s for s in schemes if s in ("FBS", "rFBS")]
    if fbs_kinds:
        since, to = _period(ctx, fbs_kinds)
        for part in _pages(ctx, "/v4/posting/fbs/list", since, to):
            rows = [r for r in parse(ctx.code, part, fbs_scheme) if r["scheme"] in fbs_kinds]
            n += db.upsert("hist_posting_item", rows)
    return n
