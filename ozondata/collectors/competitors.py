"""Цены конкурентов на Wildberries — раз в день, по списку dim_competitor (marketplace='wb', active=1).

Открытая карточка WB (без ключа, см. clients.WbClient): пачками по BATCH артикулов, не чаще раза в 2,5 с.
Если одинаковые nm_id есть у нескольких магазинов, в одном запуске они запрашиваются один раз (общий кэш запуска).
Артикул без карточки сохраняется со status='not_found'; пачка, на которую WB не ответил, — со status='error',
а сборщик в конце получает ошибку (остальные сборщики и магазины работают дальше).
"""
import logging
import threading

from .. import competitors, db
from ..http import ApiError
from . import register
from .util import chunks, step

log = logging.getLogger(__name__)
BATCH = 20

_cache_lock = threading.Lock()
_ozon_lock = threading.Lock()


def fetch(ctx, nms):
    """Карточки WB по nm_id с общим на запуск кэшем. → {nm: товар | None | ApiError}."""
    with db.heavy(_cache_lock):       # магазины собираются параллельно — один запрос за раз и без повторов
        cache = getattr(ctx, "public_cards", {})
        got = cache.get("wb")
        need = list(nms)
        if got is None:
            got = cache["wb"] = {}
            # Весь список соседних магазинов читаем один раз на запуск.
            run = db.rows("SELECT shops FROM runs WHERE run_id=?", (ctx.run_id,))
            codes = (run[0]["shops"] or "").split(",") if run else []
            others = [s for s in codes if s and s != ctx.code]
            for shops in chunks(others, 500):
                need.extend(n for n, in db.tuples(
                    """SELECT DISTINCT article FROM dim_competitor WHERE shop IN (%s)
                       AND marketplace='wb' AND COALESCE(active,1)=1""" % ",".join("?" * len(shops)), shops))
        need = [n for n in dict.fromkeys(need) if n not in got]
        for part in chunks(need, BATCH):
            try:
                found = {}
                for p in ctx.wb.detail(part):
                    if p.get("id") is not None:
                        found[str(p["id"])] = competitors.parse_wb(p)
                for n in part:
                    got[n] = found.get(n)
            except ApiError as e:
                log.warning("WB: %s", e)
                for n in part:
                    got[n] = e
        return {n: got[n] for n in nms}


@register(name="competitors_wb", title="Цены конкурентов WB", group="competitors", kind="snapshot",
          schedule="daily", api="wb_public", order=95, tables=["snap_competitor_price"])
def run_competitors(ctx):
    lst = competitors.active_wb(ctx.code)
    if not lst:
        return 0
    res = fetch(ctx, [r["article"] for r in lst])
    rows, errors = [], []
    for c in lst:
        p = res.get(c["article"])
        row = {"shop": ctx.code, "group_key": c["group_key"], "marketplace": "wb", "article": c["article"],
               "slot": ctx.slot, "snapshot_at": ctx.snapshot_at, "date_msk": ctx.date_msk}
        if isinstance(p, ApiError):
            row["status"] = "error"
            errors.append(p)
        elif p is None:
            row["status"] = "not_found"
        else:
            row.update(p)
        rows.append(row)
    n = db.upsert("snap_competitor_price", rows)
    if errors:
        raise ApiError(errors[0].status, "WB не ответил по %d из %d артикулов: %s" % (
            sum(1 for r in rows if r["status"] == "error"), len(rows), errors[0].message), "WB")
    return n



@register(name="competitors_ozon", title="Цены конкурентов Ozon", group="competitors", kind="snapshot",
          schedule="daily", api="ozon_public", order=96, tables=["snap_competitor_price"])
def run_ozon(ctx):
    items = db.rows("""SELECT group_key, article FROM dim_competitor
                       WHERE shop=? AND marketplace='ozon' AND COALESCE(active,1)=1
                       ORDER BY article, group_key""", (ctx.code,))
    if not items:
        return 0
    cards = {}
    total = len({item["article"] for item in items})
    stop_reason = None
    for item in items:
        sku = item["article"]
        if sku in cards:
            continue
        step(ctx, len(cards), total, "Карточки Ozon")
        with db.heavy(_ozon_lock):
            cache = getattr(ctx, "public_cards", {}).setdefault("ozon", {})
            card = cache.get(sku)
            if card is None:
                card = {"status": stop_reason} if stop_reason else ctx.ozon_card.detail(sku)
                if card["status"] in ("ok", "not_found", "out_of_stock"):
                    cache[sku] = card
        if card["status"] in ("blocked", "limited"):
            stop_reason = card["status"]
        cards[sku] = card
    rows = [dict(cards[item["article"]], shop=ctx.code, group_key=item["group_key"], marketplace="ozon",
                 article=item["article"], slot=ctx.slot, snapshot_at=ctx.snapshot_at, date_msk=ctx.date_msk)
            for item in items]
    for row in rows:
        for key in ("price", "name", "in_stock"):
            row.setdefault(key, None)
    count = db.upsert("snap_competitor_price", rows)
    failed = [c["status"] for c in cards.values() if c["status"] not in ("ok", "not_found", "out_of_stock")]
    if failed:
        raise ApiError(0, "Не получили цену Ozon по %d из %d SKU (%s)" %
                       (len(failed), total, ", ".join(sorted(set(failed)))), "Ozon")
    return count
