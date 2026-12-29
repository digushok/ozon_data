"""Возвраты и отмены FBO / FBS — /v1/returns/list.

hist_return — каждый возврат: какое отправление и товар, сколько штук, тип (отмена до вручения, отказ
при вручении, клиентский возврат после вручения), причина, статус и даты.
По нему витрина считает заказы «после отмен и возвратов» на дату заказа и ДРР от них.

Первый сбор — за последний год (как заказы), дальше каждый день — последние 30 дней
(или history_days, если больше) по дате изменения статуса возврата: так подтягиваются и новые возвраты
по старым заказам. Озон не пишет, какой период отдаёт за один запрос, поэтому период идёт кусками
по 30 дней, а если Озон отказывает — кусками короче.
"""
import logging
from datetime import timedelta

from .. import config, db
from ..http import ApiError
from ..perfreport import ru_date
from . import register
from .util import dirty, intv, mart_from, num, step

log = logging.getLogger("ozondata.returns")

PAGE = 500
REFETCH_DAYS = 30
FIRST_DAYS = 364
WINDOW = 30


def parse(shop, returns):
    out = []
    for r in returns:
        p = r.get("product") or {}
        lg = r.get("logistic") or {}
        vs = r.get("visual") or {}
        st = vs.get("status") or {}
        if not r.get("id"):
            continue
        out.append({
            "shop": shop, "return_id": intv(r.get("id")), "schema": r.get("schema"), "type": r.get("type"),
            "posting_number": r.get("posting_number"), "order_number": r.get("order_number"),
            "order_id": intv(r.get("order_id")), "sku": intv(p.get("sku")), "offer_id": p.get("offer_id"),
            "name": p.get("name"), "quantity": num(p.get("quantity")),
            "price": num((p.get("price") or {}).get("price")),
            "reason": r.get("return_reason_name"),
            "status": st.get("display_name") or st.get("sys_name"), "status_sys": st.get("sys_name"),
            "status_changed_at": vs.get("change_moment"),
            "return_date": lg.get("return_date"), "return_date_msk": ru_date(lg.get("return_date")),
            "final_moment": lg.get("final_moment"),
            "compensated_at": lg.get("cancelled_with_compensation_moment"),
        })
    return out


def _first_done(shop):
    return bool(db.rows("""SELECT 1 FROM run_methods WHERE shop=? AND collector='returns' AND status='ok' LIMIT 1""",
                        (shop,)))


def _windows(ctx):
    to = config.now_utc()
    if ctx.extra.get("date_from"):
        from datetime import date
        days = (to.date() - date.fromisoformat(ctx.extra["date_from"][:10])).days + 1
    elif _first_done(ctx.code):
        days = max(int(ctx.settings["history_days"]), REFETCH_DAYS) + 1
    else:
        days = FIRST_DAYS
    return to - timedelta(days=min(days, FIRST_DAYS)), to


def _fetch(ctx, start, end):
    """Все страницы за [start, end) — по last_id."""
    last_id, seen = 0, set()
    while True:
        r = ctx.seller.post("/v1/returns/list", {
            "filter": {"visual_status_change_moment": {"time_from": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                       "time_to": end.strftime("%Y-%m-%dT%H:%M:%SZ")}},
            "limit": PAGE, "last_id": last_id})
        items = r.get("returns") or []
        yield items
        ids = [x.get("id") for x in items if x.get("id")]
        if not r.get("has_next") or not ids or ids[-1] in seen:
            break
        seen.add(ids[-1])
        last_id = ids[-1]


@register(name="returns", title="Возвраты и отмены", group="orders", kind="history",
          schedule="daily", order=32, tables=["hist_return"])
def run(ctx):
    from .. import rfbs
    start, to = _windows(ctx)
    ex = rfbs.skus(ctx.code)
    window, n, postings, short = WINDOW, 0, set(), ctx.extra.get("short")
    first, span = start, max((to - start).total_seconds(), 1)
    while start < to:
        step(ctx, (start - first).total_seconds(), span, "период с %s" % start.strftime("%d.%m.%Y"))
        end = min(start + timedelta(days=window), to)
        try:
            for part in _fetch(ctx, start, end):
                rows = [x for x in rfbs.keep(ctx.code, parse(ctx.code, part), excluded=ex)
                        if str(x["schema"] or "").upper() != "RFBS"]       # rFBS программа не учитывает
                # ежечасно — только то, что поменялось; ежедневный сбор пересчитывает всё, начиная с самого раннего
                fresh = [x for pair in db.changed("hist_return", rows, ("posting_number", "sku", "quantity"))
                         for x in pair if x] if short else rows
                n += db.upsert("hist_return", rows)
                postings |= {x["posting_number"] for x in fresh if x["posting_number"]}
        except ApiError as e:
            if e.status == 400 and window > 1 and any(w in str(e.message).lower()
                                                      for w in ("range", "interval", "period", "days")):
                window = max(1, window // 2)
                log.info("%s: Озон не принял период возвратов, уменьшаю до %d дн", ctx.code, window)
                continue
            raise
        start = end
    # возврат меняет заказы того дня, когда заказ сделан, — витрину пересчитать с самого раннего такого дня
    days = set()
    for chunk in [list(postings)[i:i + 500] for i in range(0, len(postings), 500)]:
        days |= {r["d"] for r in db.rows("SELECT DISTINCT date_msk d FROM hist_posting_item WHERE shop=? AND "
                                         "posting_number IN (%s)" % ",".join("?" * len(chunk)), [ctx.code] + chunk)}
    days.discard(None)
    dirty(ctx, days)
    if not short:
        mart_from(ctx, min(days, default=None))
    return n
