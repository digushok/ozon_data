"""Вопросы покупателей о своих товарах — /v1/question/list, раз в день.

Храним без текста и имени автора: SKU, дату публикации, статус, число ответов. Вопросов всего на конец дня
и новых за день — в витрине (questions_total, questions_new), накопительно по дате публикации по Москве.

По документации метод доступен с подпиской Premium Plus; без доступа Озон отвечает 403 — сбор получает статус
skipped (needs="questions", см. probe.py), а не ошибку. Первый сбор — все вопросы; дальше — опубликованные за
последние 30 дней (или history_days): подтягиваются статусы и число ответов. Повторный сбор дублей не даёт.
"""
import logging
from datetime import date, timedelta

from .. import config, db
from ..perfreport import ru_date
from . import register
from .util import intv, save_feedback

log = logging.getLogger("ozondata.questions")

PAGE = 100            # максимум Озона для /v1/question/list
REFETCH_DAYS = 30


def parse(shop, items):
    out = []
    for q in items:
        qid = q.get("id")
        if not qid:
            continue
        out.append({"shop": shop, "question_id": str(qid), "sku": intv(q.get("sku")),
                    "published_at": q.get("published_at"), "date_msk": ru_date(q.get("published_at")),
                    "status": q.get("status"), "answers_count": intv(q.get("answers_count"))})
    return out


def _first_done(shop):
    return bool(db.rows("SELECT 1 FROM run_methods WHERE shop=? AND collector='questions' AND status='ok' LIMIT 1",
                        (shop,)))


def _since(ctx):
    now = config.now_utc()
    if ctx.extra.get("date_from"):
        days = (now.date() - date.fromisoformat(ctx.extra["date_from"][:10])).days + 1
    elif _first_done(ctx.code):
        days = max(int(ctx.settings["history_days"]), REFETCH_DAYS) + 1
    else:
        return None
    return now - timedelta(days=days)


def _fetch(ctx, since):
    flt = {"status": "ALL"}
    if since is not None:
        flt["date_from"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        flt["date_to"] = config.iso(config.now_utc() + timedelta(hours=1))
    last_id, seen = "", set()
    while True:
        r = ctx.seller.post("/v1/question/list", {"filter": flt, "limit": PAGE, "sort_dir": "ASC",
                                                  "last_id": last_id})
        items = r.get("questions") or []
        yield items
        nxt = r.get("last_id") or ""
        if not r.get("has_next") or not items or not nxt or nxt in seen:
            break
        seen.add(nxt)
        last_id = nxt


@register(name="questions", title="Вопросы покупателей", group="reviews", kind="history", schedule="daily",
          needs="questions", order=73, tables=["hist_question"])
def run(ctx):
    since = _since(ctx)
    n = save_feedback(ctx, "hist_question", _fetch(ctx, since), parse,
                      ("sku", "date_msk"), since)
    log.info("%s: вопросов записано %d", ctx.code, n)
    return n
