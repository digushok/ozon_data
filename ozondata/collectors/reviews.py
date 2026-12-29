"""Отзывы покупателей на свои товары — /v2/review/list, раз в день.

Озон не отдаёт среднюю оценку товара отдельным полем, поэтому храним сами отзывы (без текста): SKU, оценку,
дату публикации и статус. Средняя оценка, число отзывов и новые отзывы за день считаются в витрине накопительно
по дате публикации (mart.rebuild → product_rating, product_reviews, product_reviews_new).

Метод доступен только с подпиской «Управление отзывами» или Premium Pro: без неё Озон отвечает 403,
сборщик получает статус skipped (needs="reviews", см. probe.py), а не ошибку.

Первый сбор — все отзывы магазина; дальше — опубликованные за последние 30 дней (или history_days, если больше):
так подтягиваются статусы и отзывы, которые Озон опубликовал с задержкой. Повторный сбор обновляет строки
по review_id, дублей нет.
"""
import logging
from datetime import date, timedelta

from .. import config, db
from ..perfreport import ru_date
from . import register
from .util import intv, mart_from

log = logging.getLogger("ozondata.reviews")

PAGE = 100            # максимум Озона для /v2/review/list (минимум — 20)
REFETCH_DAYS = 30


def parse(shop, reviews):
    out = []
    for r in reviews:
        rid = r.get("id")
        if not rid:
            continue
        rating = intv(r.get("rating"))
        part = r.get("is_rating_participant")
        out.append({
            "shop": shop, "review_id": str(rid), "sku": intv(r.get("sku")),
            "rating": rating if rating and 1 <= rating <= 5 else None,
            "published_at": r.get("published_at"), "date_msk": ru_date(r.get("published_at")),
            "status": r.get("status"), "order_status": r.get("order_status"),
            "is_rating_participant": None if part is None else (1 if part else 0),
        })
    return out


def _first_done(shop):
    return bool(db.rows("SELECT 1 FROM run_methods WHERE shop=? AND collector='reviews' AND status='ok' LIMIT 1",
                        (shop,)))


def _since(ctx):
    """С какого момента запрашивать отзывы; None — все."""
    now = config.now_utc()
    if ctx.extra.get("date_from"):
        days = (now.date() - date.fromisoformat(ctx.extra["date_from"][:10])).days + 1
    elif _first_done(ctx.code):
        days = max(int(ctx.settings["history_days"]), REFETCH_DAYS) + 1
    else:
        return None
    return now - timedelta(days=days)


def _fetch(ctx, since):
    """Все страницы по last_id (от старых к новым)."""
    filters = {"status": "ALL"}
    if since is not None:
        filters["published_from"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        filters["published_to"] = config.iso(config.now_utc() + timedelta(hours=1))
    last_id, seen = "", set()
    while True:
        r = ctx.seller.post("/v2/review/list", {"filters": filters, "limit": PAGE, "sort_dir": "ASC",
                                                "last_id": last_id})
        items = r.get("reviews") or []
        yield items
        nxt = r.get("last_id") or (items[-1].get("id") if items else "")
        if not r.get("has_next") or not items or not nxt or nxt in seen:
            break
        seen.add(nxt)
        last_id = nxt


@register(name="reviews", title="Отзывы на товары", group="reviews", kind="history", schedule="daily",
          needs="reviews", order=72, tables=["hist_review"])
def run(ctx):
    from .. import rfbs
    since = _since(ctx)
    ex = rfbs.skus(ctx.code)
    n, first = 0, None
    for part in _fetch(ctx, since):
        rows = rfbs.keep(ctx.code, parse(ctx.code, part), excluded=ex)
        # счётчики накопительные: поменялась запись прошлых недель — пересчитать витрину с её дня
        mart_from(ctx, min((x["date_msk"] for pair in db.changed("hist_review", rows, ("sku", "date_msk", "rating", "is_rating_participant"))
                            for x in pair if x and x["date_msk"]), default=None) if since else None)
        n += db.upsert("hist_review", rows)
        days = [x["date_msk"] for x in rows if x["date_msk"]]
        if days and (first is None or min(days) < first):
            first = min(days)
    # первая загрузка приносит отзывы за всё время — пересчитать витрину за все дни, где она уже есть
    if since is None and first:
        start = db.rows("SELECT MIN(date_msk) d FROM mart_daily_sku WHERE shop=?", (ctx.code,))[0]["d"]
        start = max(first, start) if start else first
        ctx.extra["mart_from"] = min(start, ctx.extra.get("mart_from") or start)
    log.info("%s: отзывов записано %d (%s)", ctx.code, n, "все" if since is None else "с " + config.iso(since))
    return n
