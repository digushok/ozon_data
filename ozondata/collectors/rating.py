"""Рейтинг продавца и контент-рейтинг карточек — раз в день.

/v1/rating/summary — текущие значения всех рейтингов (индекс цен, доставка вовремя, средняя оценка товаров,
                     оценка работы FBO…), индекс локализации, Premium / Premium Plus;
/v1/rating/history — значения рейтингов по дням: первый сбор — за 90 дней, дальше — последние 14;
/v1/product/rating-by-sku — контент-рейтинг карточки (0–100): насколько полно заполнена.
"""
import logging
from datetime import timedelta

from .. import config, db
from ..http import ApiError
from ..perfreport import ru_date
from . import register
from .util import chunks, dumps, intv, num

# рейтинги, которые запрашиваем в истории всегда (плюс всё, что пришло в summary)
KNOWN = ["rating_on_time", "rating_review_avg_score_total", "rating_ssl", "rating_on_time_supply_delivery",
         "rating_order_accuracy", "rating_on_time_supply_cancellation", "rating_price_green",
         "rating_price_yellow", "rating_price_red", "rating_price_super"]
log = logging.getLogger(__name__)
FIRST_DAYS = 90
WINDOW = 30      # дней в одном запросе /v1/rating/history (при «too wide range» — меньше)


def parse_summary(shop, r, date_msk):
    out = []
    for g in r.get("groups") or []:
        for it in g.get("items") or []:
            ch = it.get("change") or {}
            out.append({"shop": shop, "date_msk": date_msk, "rating": it.get("rating") or it.get("name"),
                        "name": it.get("name"), "group_name": g.get("group_name"),
                        "value": num(it.get("current_value")), "past_value": num(it.get("past_value")),
                        "status": it.get("status"), "value_type": it.get("value_type"),
                        "good_direction": it.get("rating_direction"), "change_direction": ch.get("direction"),
                        "change_meaning": ch.get("meaning"), "source": "summary"})
    loc = r.get("localization_index") or {}
    if loc.get("localization_percentage") is not None:
        out.append({"shop": shop, "date_msk": date_msk, "rating": "localization_index",
                    "name": "Индекс локализации", "group_name": "Логистика",
                    "value": num(loc.get("localization_percentage")), "value_type": "PERCENT",
                    "status": loc.get("calculation_date"), "source": "summary"})
    for flag_name, title in (("premium", "Подписка Premium"), ("premium_plus", "Подписка Premium Plus"),
                             ("penalty_score_exceeded", "Превышен баланс штрафных баллов")):
        if flag_name in r:
            out.append({"shop": shop, "date_msk": date_msk, "rating": flag_name, "name": title,
                        "group_name": "Магазин", "value": 1.0 if r.get(flag_name) else 0.0,
                        "value_type": "FLAG", "source": "summary"})
    return [x for x in out if x["rating"]]


def parse_history(shop, r):
    out = []
    for rt in r.get("ratings") or []:
        for v in rt.get("values") or []:
            d = ru_date(v.get("date_to") or v.get("date_from"))
            st = v.get("status") or {}
            if not d:
                continue
            out.append({"shop": shop, "date_msk": d, "rating": rt.get("rating"), "value": num(v.get("value")),
                        "status": "danger" if st.get("danger") else "warning" if st.get("warning") else
                        ("premium" if st.get("premium") else None),
                        "danger_threshold": num(rt.get("danger_threshold")),
                        "warning_threshold": num(rt.get("warning_threshold")),
                        "premium_threshold": num(rt.get("premium_threshold")), "source": "history"})
    return out


def _history(ctx, days, ratings):
    """История рейтингов кусками: Озон отвечает «too wide range» на длинный период (предел не документирован).

    Начинаем с окна WINDOW дней; на «too wide range» окно делится пополам и тот же кусок запрашивается снова.
    """
    to = config.now_utc()
    start = to - timedelta(days=days)
    window = WINDOW
    while start < to:
        end = min(start + timedelta(days=window), to)
        try:
            yield ctx.seller.post("/v1/rating/history", {
                "date_from": start.strftime("%Y-%m-%dT00:00:00Z"),
                "date_to": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "ratings": ratings, "with_premium_scores": False})
        except ApiError as e:
            if e.status == 400 and "wide" in str(e.message).lower() and window > 1:
                window = max(1, window // 2)
                log.info("рейтинг: Озон просит период короче — окно %s дн", window)
                continue
            raise
        start = end


@register(name="seller_rating", title="Рейтинг продавца", group="rating", kind="history", schedule="daily",
          order=70, tables=["hist_seller_rating"])
def run_rating(ctx):
    summary = ctx.seller.post("/v1/rating/summary", {})
    today = ctx.date_msk
    names = [x["rating"] for x in parse_summary(ctx.code, summary, today)
             if x["rating"].startswith("rating_")]
    have = db.rows("SELECT 1 FROM hist_seller_rating WHERE shop=? AND source='history' LIMIT 1", (ctx.code,))
    days = int(ctx.settings["history_days"]) if have else FIRST_DAYS
    n = 0
    rows = []
    for hist in _history(ctx, days, sorted(set(KNOWN) | set(names))):
        rows += parse_history(ctx.code, hist)
    # названия и группы — из summary
    meta = {x["rating"]: x for x in parse_summary(ctx.code, summary, today)}
    for x in rows:
        m = meta.get(x["rating"]) or {}
        x.update({k: m.get(k) for k in ("name", "group_name", "value_type", "good_direction") if m.get(k)})
    n += db.upsert("hist_seller_rating", rows)
    n += db.upsert("hist_seller_rating", parse_summary(ctx.code, summary, today))   # сегодня — текущее значение
    return n


@register(name="content_rating", title="Контент-рейтинг карточек", group="rating", kind="snapshot",
          schedule="daily", order=71, tables=["snap_content_rating"])
def run_content(ctx):
    skus = [r["sku"] for r in db.rows("SELECT DISTINCT sku FROM dim_sku WHERE shop=?", (ctx.code,))]
    n = 0
    for part in chunks(skus, 100):
        r = ctx.seller.post("/v1/product/rating-by-sku", {"skus": [str(s) for s in part]})
        n += db.upsert("snap_content_rating", [
            {"shop": ctx.code, "date_msk": ctx.date_msk, "sku": intv(p.get("sku")), "rating": num(p.get("rating")),
             "groups_json": dumps([{k: g.get(k) for k in ("key", "name", "rating", "weight", "improve_at_least")}
                                   for g in p.get("groups") or []])}
            for p in r.get("products") or [] if intv(p.get("sku"))])
    return n
