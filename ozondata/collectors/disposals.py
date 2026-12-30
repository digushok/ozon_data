"""Списанные товары FBO — /v1/analytics/decommissioned-goods (раздел «FBO → Списанные товары» в ЛК).

Утилизация возвратов и отмен, утилизация по заявке, брак и потери: какой товар, сколько штук, причина, плата за
утилизацию и компенсация. По штукам финансы считают себестоимость потерянного товара (finance.disposed); сама плата
и компенсация приходят в начислениях, поэтому отсюда второй раз не вычитаются.

Первый сбор — за год, дальше — последние REFETCH_DAYS дней (компенсация появляется позже списания). У строки нет
номера, поэтому период заменяется целиком. Предел периода Озон не пишет: отказал — кусок короче.
"""
import logging
from collections import Counter
from datetime import date, timedelta
from operator import itemgetter

from .. import config, db
from ..http import ApiError
from ..perfreport import ru_date
from . import register
from .util import intv, num, step

log = logging.getLogger("ozondata.disposals")

PATH = "/v1/analytics/decommissioned-goods"
PAGE = 99                 # больше Озон не отдаёт
MAX_PAGES = 2000
FIRST_DAYS = 364
REFETCH_DAYS = 45
WINDOW = 30


def parse(shop, items):
    out, seen = [], Counter()
    for r in items:
        sku, q, d = intv(r.get("sku")), num(r.get("quantity")), ru_date(r.get("date"))
        if not sku or not d or not q:
            continue
        x = {"shop": shop, "date_msk": d, "sku": sku, "posting_number": r.get("posting_number") or None,
             "supply_id": intv(r.get("supply_id")) or None, "schema": r.get("delivery_schema"),
             "reason": r.get("dispose_reason"), "quantity": q, "disposal_fee": num(r.get("disposal_fee")),
             "compensation_type": r.get("compensation_type"),
             "compensation_price": num(r.get("compensation_price"))}
        k = "|".join(str(v or "") for v in (r.get("date"), sku, x["posting_number"], x["supply_id"], x["schema"],
                                            x["reason"]))
        seen[k] += 1              # одинаковые списания за один момент — разные строки
        x["row_key"] = "%s|%d" % (k, seen[k])
        out.append(x)
    return out


def _pages(ctx, schema, a, b):
    """Все строки за дни a…b по Москве. Период берётся с запасом в день, лишнее отсекает вызывающий."""
    body = {"filter": {"date_from": (a - timedelta(days=1)).isoformat() + "T21:00:00Z",
                       "date_to": (b + timedelta(days=1)).isoformat() + "T20:59:59Z", "delivery_schema": schema},
            "page_size": PAGE, "sort_by": "DATE", "sort_dir": "ASC"}
    first = ctx.seller.post(PATH, dict(body, page=1)).get("items") or []
    out = list(first)
    try:      # с какой страницы Озон считает, не написано: если с нуля, без нулевой потерялось бы начало
        zero = ctx.seller.post(PATH, dict(body, page=0), retries=1).get("items") or []
    except ApiError as e:
        if e.status in (401, 403, 429):
            raise
        zero = []
    if zero and zero != first:
        out = zero + out
    page, part = 1, first
    while len(part) >= PAGE:
        page += 1
        if page > MAX_PAGES:
            raise ApiError(0, "Слишком много страниц списаний", PATH)
        nxt = ctx.seller.post(PATH, dict(body, page=page)).get("items") or []
        if nxt == part:
            raise ApiError(0, "Повтор страницы списаний", PATH)
        part = nxt
        out += part
    return out


def _replace(shop, a, b, rows):
    """Заменить период. → самый ранний день, где что-то поменялось (с него пересчитать витрину)."""
    a, b = a.isoformat(), b.isoformat()
    key = itemgetter("date_msk", "row_key", "sku", "posting_number", "quantity")
    old = set(db.tuples("""SELECT date_msk, row_key, sku, posting_number, quantity FROM hist_disposal
                           WHERE shop=? AND date_msk BETWEEN ? AND ?""", (shop, a, b)))
    c = db.connect()
    with db.transaction(c):
        c.execute("DELETE FROM hist_disposal WHERE shop=? AND date_msk BETWEEN ? AND ?", (shop, a, b))
        db.upsert("hist_disposal", rows, c)
    return min((k[0] for k in old ^ {key(r) for r in rows}), default=None)


@register(name="disposals", title="Списанные товары (утилизация, брак, потери)", group="finance", kind="history",
          schedule="daily", order=69, tables=["hist_disposal"])
def run(ctx):
    from .. import rfbs
    today = config.now_msk().date()
    if ctx.extra.get("date_from"):
        start = date.fromisoformat(ctx.extra["date_from"][:10])
    elif db.rows("SELECT 1 FROM run_methods WHERE shop=? AND collector='disposals' AND status='ok' LIMIT 1",
                 (ctx.code,)):
        start = today - timedelta(days=REFETCH_DAYS)
    else:
        start = today - timedelta(days=FIRST_DAYS)
    schemas = [s for s in ("FBO", "FBS") if s in (ctx.settings.get("schemes") or ["FBO"])] or ["FBO"]
    ex = rfbs.skus(ctx.code)
    n, window, first, changed = 0, WINDOW, start, None
    while start <= today:
        step(ctx, (start - first).days, (today - first).days + 1, "период с %s" % start.strftime("%d.%m.%Y"))
        end = min(start + timedelta(days=window - 1), today)
        try:
            items = [x for s in schemas for x in _pages(ctx, s, start, end)]
        except ApiError as e:
            if e.status == 400 and window > 1 and any(w in str(e.message).lower()
                                                      for w in ("range", "interval", "period", "days")):
                window = max(1, window // 2)
                log.info("%s: Озон не принял период списаний, уменьшаю до %d дн", ctx.code, window)
                continue
            raise
        lo, hi = start.isoformat(), end.isoformat()
        rows = [x for x in rfbs.keep(ctx.code, parse(ctx.code, items), excluded=ex) if lo <= x["date_msk"] <= hi]
        d = _replace(ctx.code, start, end, rows)
        changed = min(x for x in (changed, d) if x) if changed or d else None
        n += len(rows)
        start = end + timedelta(days=1)
    if changed:
        ctx.extra["mart_from"] = min(changed, ctx.extra.get("mart_from") or changed)
    return n
