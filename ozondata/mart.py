"""Витрина mart_daily_sku: магазин × SKU × дата.

Пересчитывается после каждого сбора за затронутые дни (по умолчанию — последние history_days).
Снимки: «на конец дня» = последний снимок этой даты по Москве.
"""
import bisect
from collections import defaultdict
from itertools import groupby
from datetime import date, datetime, timedelta
from operator import itemgetter

from . import competitors, config, db
from .discount import is_real_action

# Цвет индекса цены Озона числом — чтобы строить график (подписи — текстом, unit "color" в analytics.js)
COLOR_SCORE = {"SUPER": 4, "GREEN": 3, "YELLOW": 2, "RED": 1}

# Показатели для вкладки «Аналитика»: колонка витрины, подпись, единица, как считать итог.
# agg: avg — среднее по дням, sum — сумма, ("ratio", числитель, знаменатель[, множитель]) — сумма / сумма × 100
# (или × множитель: для средней цены — × 1); level — уровень (остаток): за день — сумма по товарам,
# за период — в среднем за день.
METRICS = [
    ("profit", "Чистая прибыль, ₽ (на дату начисления Озона)", "rub", "sum"),
    ("profit_margin", "Рентабельность: прибыль / продажи, %", "pct", ("ratio", "profit", "fin_revenue")),
    ("fin_revenue", "Продажи минус возвраты по начислениям, ₽", "rub", "sum"),
    ("fin_qty", "Продано минус возвращено по начислениям, шт", "int", "sum"),
    ("fin_payout", "Начислено Озоном по товару (без рекламы), ₽", "rub", "sum"),
    ("fin_commission", "Комиссия Озона по начислениям, ₽", "rub", "sum"),
    ("fin_logistics", "Логистика по начислениям, ₽", "rub", "sum"),
    ("fin_services", "Прочие услуги Озона по товару, ₽", "rub", "sum"),
    ("cogs", "Себестоимость проданного, ₽", "rub", "sum"),
    ("tax", "Налог, ₽", "rub", "sum"),
    ("drr_total", "ДРР общий: реклама / все заказы, %", "pct", ("ratio", "ads_expense", "revenue")),
    ("drr_net", "ДРР после отмен и возвратов (на дату заказа), %", "pct", ("ratio", "ads_expense", "orders_net_sum")),
    ("drr_ads", "ДРР по рекламным заказам, %", "pct", ("ratio", "ads_expense", "ads_sales")),
    ("ads_expense", "Расход на рекламу, ₽", "rub", "sum"),
    ("ads_expense_cpc", "Расход «оплата за клик», ₽", "rub", "sum"),
    ("ads_expense_cpo", "Расход «оплата за заказ», ₽", "rub", "sum"),
    ("revenue", "Заказано на сумму, ₽", "rub", "sum"),
    ("ordered_units", "Заказано, шт", "int", "sum"),
    ("ads_sales", "Заказы из рекламы, ₽", "rub", "sum"),
    ("ads_share", "Доля заказов из рекламы, %", "pct", ("ratio", "ads_sales", "revenue")),
    ("ads_clicks", "Клики в рекламе", "int", "sum"),
    ("orders_qty", "Заказы по выбранным схемам, шт (без отмен)", "int", "sum"),
    ("orders_sum", "Заказы по выбранным схемам, ₽ (без отмен)", "rub", "sum"),
    ("orders_returned_sum", "Из них потом вернули, ₽ (на дату заказа)", "rub", "sum"),
    ("orders_net_sum", "Заказы после отмен и возвратов, ₽ (на дату заказа)", "rub", "sum"),
    ("order_price_avg", "Средняя цена продавца в заказах, ₽", "rub", ("ratio", "orders_sum", "orders_qty", 1)),
    ("customer_order_price_avg", "Заплатил покупатель в заказах, ₽ за шт", "rub",
     ("ratio", "orders_customer_sum", "orders_customer_qty", 1)),
    ("customer_paid_share", "Покупатель заплатил, % от цены продавца (по заказам)", "pct",
     ("ratio", "orders_customer_sum", "orders_customer_seller_sum")),
    ("ozon_discount_orders_pct", "Скидка за счёт Озона в заказах, % от цены продавца", "pct",
     ("ratio", "orders_ozon_discount_sum", "orders_customer_seller_sum")),
    ("buyer_discount_orders_pct", "Вся скидка покупателю в заказах, % от зачёркнутой цены", "pct",
     ("ratio", "orders_buyer_discount_sum", "orders_customer_old_sum")),
    ("ozon_bank_share", "Доля оплат картой Ozon Банка, %", "pct", ("ratio", "orders_ozon_bank_qty", "orders_qty")),
    ("premium_share", "Доля покупателей с Ozon Premium, %", "pct", ("ratio", "orders_premium_qty", "orders_qty")),
    ("cancel_share", "Доля отмен, %", "pct", ("ratio", "orders_cancelled_qty", "orders_all_qty")),
    ("orders_payout", "Выплата продавцу по заказам, ₽", "rub", "sum"),
    ("orders_commission", "Комиссия Озона по заказам, ₽", "rub", "sum"),
    ("buyer_share_avg", "Доля: цена покупателя / цена продавца", "ratio", "avg"),
    ("customer_price_avg", "Цена покупателя (средняя за день)", "rub", "avg"),
    ("seller_price_avg", "Цена с акциями продавца (средняя)", "rub", "avg"),
    ("ozon_discount_pct_eod", "Скидка за счёт Ozon, %", "pct", "avg"),
    ("price_eod", "Цена продавца без акций", "rub", "avg"),
    ("old_price_eod", "Зачёркнутая цена", "rub", "avg"),
    ("min_price_eod", "Минимальная цена", "rub", "avg"),
    ("color_index_score_eod", "Индекс цены Озона: невыгодная … супервыгодная", "color", "avg"),
    ("idx_ozon_value_eod", "Индекс цены к конкурентам на Ozon", "num", "avg"),
    ("idx_external_value_eod", "Индекс цены к другим площадкам", "num", "avg"),
    ("stock_available", "Остаток FBO в наличии, шт", "int", "level"),
    ("stock_clusters", "В скольких кластерах есть в наличии", "num", "avg"),
    ("stock_idc", "На сколько дней хватит остатка", "num", "avg"),
    ("local_index", "Индекс локальных продаж товара, %", "pct", ("ratio", "local_qty", "local_total_qty")),
    ("local_overpayment", "Переплата за нелокальную логистику, ₽", "rub", "sum"),
    ("ozon_actions", "В скольких акциях Озона участвует", "num", "avg"),
    ("action_price_min", "Цена по акции Озона (самая низкая), ₽", "rub", "avg"),
    ("content_rating", "Контент-рейтинг карточки, 0–100", "num", "avg"),
    ("product_rating", "Средняя оценка товара покупателями, 1–5", "num", "avg"),
    ("product_reviews", "Отзывов на товар всего", "int", "level"),
    ("product_reviews_new", "Новых отзывов за день", "int", "sum"),
    ("shop_localization", "Индекс локализации магазина, %", "pct", "avg"),
    ("shop_review_avg", "Средняя оценка товаров магазина", "num", "avg"),
    ("shop_price_green", "Рейтинг продавца: выгодный индекс цен", "num", "avg"),
    ("hits_view", "Показы товара всего", "int", "sum"),
    ("session_view", "Посетители карточки и поиска", "int", "sum"),
    ("hits_tocart", "Добавления в корзину", "int", "sum"),
    ("conv_tocart", "Конверсия в корзину, %", "pct", "avg"),
    ("position_category", "Позиция в поиске и каталоге", "num", "avg"),
    ("price_changes", "Смен цены за день", "int", "sum"),
    ("comp_ozon_median", "Конкуренты Ozon: медиана цен группы, ₽", "rub", "avg"),
    ("comp_ozon_min", "Конкуренты Ozon: минимальная цена группы, ₽", "rub", "avg"),
    ("comp_ozon_gap_median", "Наша цена к медиане конкурентов Ozon, %", "pct", "avg"),
    ("comp_ozon_count", "Конкуренты Ozon: сколько с ценой", "num", "avg"),
    ("comp_wb_median", "Конкуренты WB: медиана цен группы, ₽", "rub", "avg"),
    ("comp_wb_min", "Конкуренты WB: минимальная цена группы, ₽", "rub", "avg"),
    ("comp_wb_gap_median", "Наша цена к медиане конкурентов WB, %", "pct", "avg"),
    ("comp_wb_count", "Конкуренты WB: сколько с ценой", "num", "avg"),
    ("comp_wb_in_stock", "Конкуренты WB: сколько в наличии", "num", "avg"),
    ("comp_wb_in_stock_change", "Конкуренты WB: изменение числа в наличии за сутки", "num", "sum"),
    # ---- с 1.6.0 ----
    ("action_days", "Дней подряд в акциях Озона", "num", "avg"),
    ("boost_max", "Бустинг в акциях Озона (макс. за день), %", "pct", "avg"),
    ("elastic_boost", "В эластичном бустинге (доля дней)", "num", "avg"),
    ("action_units_share", "Доля штук, проданных с акцией Озона, %", "pct", "avg"),
    ("paid_known_share", "Доля штук с известной ценой покупателя, %", "pct", "avg"),
    ("multi_item_share", "Доля штук из заказов с несколькими штуками, %", "pct", "avg"),
    ("top_cluster_share", "Доля штук в главный кластер доставки (за 28 дней), %", "pct", "avg"),
    ("clusters_to_count", "Кластеров доставки за день", "num", "avg"),
    ("fin_points", "Баллы за скидки по начислениям, ₽", "rub", "sum"),
    ("fin_partner", "Партнёрские программы по начислениям, ₽", "rub", "sum"),
    ("ads_expense_search", "Реклама: продвижение в поиске, ₽", "rub", "sum"),
    ("ads_expense_banner", "Реклама: трафареты, ₽", "rub", "sum"),
    ("card_age_days", "Возраст карточки, дней", "num", "avg"),
    ("questions_total", "Вопросов о товаре всего", "int", "level"),
    ("questions_new", "Новых вопросов за день", "int", "sum"),
]
METRIC_BY_ID = {m[0]: m for m in METRICS}

# Темы «Аналитики»: каждый показатель — ровно в одной теме (проверяет tests/test_overview.py). Первые 8 — плитки,
# остальные — под «Ещё показатели». (показатель, короткое название, куда хорошо: 1 — рост, -1 — снижение, 0 — нейтрально)
THEMES = [
    ("Продажи", [
        ("revenue", "Заказано, ₽", 1), ("ordered_units", "Заказано, шт", 1),
        ("orders_net_sum", "После отмен и возвратов, ₽", 1), ("order_price_avg", "Средняя цена в заказе", 0),
        ("cancel_share", "Доля отмен", -1), ("session_view", "Посетители", 1),
        ("hits_tocart", "Добавления в корзину", 1), ("conv_tocart", "Конверсия в корзину", 1),
        ("hits_view", "Показы", 1), ("position_category", "Позиция в поиске", -1),
        ("orders_qty", "Заказы без отмен, шт", 1), ("orders_sum", "Заказы без отмен, ₽", 1),
        ("orders_returned_sum", "Потом вернули, ₽", -1), ("multi_item_share", "Штук из заказов на 2+ шт", 0)]),
    ("Реклама", [
        ("ads_expense", "Расход на рекламу", 0), ("drr_total", "ДРР общий", -1),
        ("drr_net", "ДРР после отмен и возвратов", -1), ("drr_ads", "ДРР по рекламным заказам", -1),
        ("ads_sales", "Заказы из рекламы, ₽", 1), ("ads_share", "Доля заказов из рекламы", 0),
        ("ads_clicks", "Клики в рекламе", 1), ("ads_expense_cpo", "Оплата за заказ", 0),
        ("ads_expense_cpc", "Оплата за клик", 0), ("ads_expense_search", "Продвижение в поиске", 0),
        ("ads_expense_banner", "Трафареты", 0)]),
    ("Цены и скидка", [
        ("price_eod", "Цена продавца без акций", 0), ("seller_price_avg", "Цена с акциями продавца", 0),
        ("customer_order_price_avg", "Платит покупатель, за шт", 0),
        ("ozon_discount_orders_pct", "Скидка Озона в заказах", 1),
        ("customer_paid_share", "Платит, % от цены продавца", 0), ("color_index_score_eod", "Индекс цены Озона", 1),
        ("ozon_actions", "Акций Озона на товар", 0), ("action_price_min", "Цена по акции Озона", 0),
        ("customer_price_avg", "Цена покупателя за день", 0), ("buyer_share_avg", "Цена покупателя / продавца", 0),
        ("ozon_discount_pct_eod", "Скидка Озона по снимку цен", 1),
        ("buyer_discount_orders_pct", "Вся скидка от зачёркнутой", 0), ("old_price_eod", "Зачёркнутая цена", 0),
        ("min_price_eod", "Минимальная цена", 0), ("idx_ozon_value_eod", "Индекс к конкурентам Ozon", -1),
        ("idx_external_value_eod", "Индекс к другим площадкам", -1), ("price_changes", "Смен цены", 0),
        ("action_days", "Дней подряд в акциях", 0), ("boost_max", "Бустинг в акциях", 0),
        ("elastic_boost", "Эластичный бустинг", 0), ("action_units_share", "Продано с акцией Озона", 0)]),
    ("Остатки", [
        ("stock_available", "Остаток FBO, шт", 0), ("stock_idc", "Хватит на дней", 0),
        ("stock_clusters", "Кластеров с остатком", 1), ("local_index", "Локальные продажи", 1),
        ("local_overpayment", "Переплата за логистику", -1), ("shop_localization", "Локализация магазина", 1),
        ("top_cluster_share", "Доля главного кластера", 0), ("clusters_to_count", "Кластеров доставки", 0)]),
    ("Прибыль", [
        ("profit", "Чистая прибыль", 1), ("profit_margin", "Рентабельность", 1),
        ("fin_revenue", "Продажи минус возвраты, ₽", 1), ("fin_payout", "Начислено Озоном", 1),
        ("fin_commission", "Комиссия Озона", 0), ("fin_logistics", "Логистика", 0),
        ("cogs", "Себестоимость", 0), ("tax", "Налог", 0),
        ("fin_qty", "Продано минус возвраты, шт", 1), ("fin_services", "Прочие услуги Озона", 0),
        ("fin_points", "Баллы за скидки", 0), ("fin_partner", "Партнёрские программы", 0),
        ("orders_payout", "Выплата по заказам", 1), ("orders_commission", "Комиссия по заказам", 0)]),
    ("Карточка и покупатели", [
        ("product_rating", "Оценка товара", 1), ("product_reviews_new", "Новые отзывы", 0),
        ("product_reviews", "Отзывов всего", 0), ("content_rating", "Контент-рейтинг", 1),
        ("questions_new", "Новые вопросы", 0), ("ozon_bank_share", "Платят картой Ozon Банка", 0),
        ("premium_share", "Покупатели с Premium", 0), ("shop_review_avg", "Оценка товаров магазина", 1),
        ("questions_total", "Вопросов всего", 0), ("shop_price_green", "Рейтинг: выгодные цены", 1),
        ("paid_known_share", "Известна цена покупателя", 0), ("card_age_days", "Возраст карточки, дней", 0)]),
    ("Конкуренты Ozon", [
        ("comp_ozon_median", "Медиана цен", 0), ("comp_ozon_min", "Минимальная цена", 0),
        ("comp_ozon_gap_median", "Наша цена к медиане", 0), ("comp_ozon_count", "Конкурентов с ценой", 0)]),
    ("Конкуренты WB", [
        ("comp_wb_median", "Медиана цен", 0), ("comp_wb_min", "Минимальная цена", 0),
        ("comp_wb_gap_median", "Наша цена к медиане", 0), ("comp_wb_count", "Конкурентов с ценой", 0),
        ("comp_wb_in_stock", "Конкурентов в наличии", 0), ("comp_wb_in_stock_change", "Изменение в наличии", 0)]),
]


def _days(date_from, date_to):
    d, end = date.fromisoformat(date_from), date.fromisoformat(date_to)
    while d <= end:
        yield d.isoformat()
        d += timedelta(days=1)


def _spans(days):
    """Дни → отрезки подряд идущих дней (не длиннее 14, соседние через день — вместе): [(с, по)]."""
    out = []
    for d in sorted(days):
        x = date.fromisoformat(d)
        if out and (x - out[-1][1]).days <= 2 and (x - out[-1][0]).days <= 13:
            out[-1][1] = x
        else:
            out.append([x, x])
    return out


def rebuild(shop, date_from=None, date_to=None, days=()):
    """Витрина с date_from по date_to; days — ещё отдельные более ранние дни, где поменялись заказы или возвраты."""
    today = config.now_msk().date()
    date_to = date_to or today.isoformat()
    date_from = date_from or (today - timedelta(days=int(config.settings()["history_days"]))).isoformat()
    # Длинная догрузка: не держим в памяти заказы и снимки за год.
    start, end = date.fromisoformat(date_from), date.fromisoformat(date_to)
    n = 0
    history = {}
    spans = []
    while start <= end:
        first = max(start, end - timedelta(days=13))
        spans.append((first, end))
        end = first - timedelta(days=1)
    for first, end in spans + _spans(d for d in days if d < date_from):
        with db.heavy():
            bounds = (shop, first.isoformat(), end.isoformat())
            pending = db.rows("""SELECT date_msk, revision FROM fin_days WHERE shop=?
                                AND date_msk BETWEEN ? AND ? AND mart_pending=1""", bounds)
            n += _period(*bounds, history)
            if pending:  # одновременно мог прийти новый вариант дня
                c = db.connect()
                with db.transaction(c):
                    c.executemany("UPDATE fin_days SET mart_pending=0 WHERE shop=? AND date_msk=? AND revision=?",
                                  ((shop, r["date_msk"], r["revision"]) for r in pending))
    return n


def _period(shop, date_from, date_to, history):
    names = {r["sku"]: r for r in db.rows(
        """SELECT s.sku, s.product_id, s.offer_id, p.name, g.group_key FROM dim_sku s
           LEFT JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id
           LEFT JOIN sku_groups g ON g.shop=s.shop AND g.sku=s.sku WHERE s.shop=?""", (shop,))}
    rows = defaultdict(dict)

    prices = db.stream("""SELECT sku, date_msk, slot, price, old_price, min_price, marketing_seller_price,
                                 color_index, idx_ozon_value, idx_external_value, auto_action_enabled, seller_actions_count
                          FROM snap_price WHERE shop=? AND date_msk BETWEEN ? AND ? AND sku IS NOT NULL
                          ORDER BY date_msk, sku, slot""", (shop, date_from, date_to))
    seller_at = {}
    for (sku, d), group in groupby(prices, lambda r: (r["sku"], r["date_msk"])):
        lst = list(group)
        for r in lst:
            seller_at[sku,r["slot"]] = r["marketing_seller_price"]
        last = lst[-1]
        sp = [x["marketing_seller_price"] for x in lst if x["marketing_seller_price"] is not None]
        changes = sum(1 for a, b in zip(sp, sp[1:]) if a != b)
        rows[(sku, d)].update({
            "price_eod": last["price"], "old_price_eod": last["old_price"], "min_price_eod": last["min_price"],
            "seller_price_eod": last["marketing_seller_price"],
            "seller_price_avg": round(sum(sp) / len(sp), 2) if sp else None,
            "color_index_eod": last["color_index"], "color_index_score_eod": COLOR_SCORE.get(last["color_index"]),
            "idx_ozon_value_eod": last["idx_ozon_value"],
            "idx_external_value_eod": last["idx_external_value"],
            "auto_action_enabled_eod": last["auto_action_enabled"],
            "seller_actions_count_eod": last["seller_actions_count"],
            "price_changes": changes, "snapshots": len(lst),
        })

    # цена покупателя — сопоставляем со снимком цены продавца того же слота
    det = db.stream("""SELECT sku, date_msk, slot, customer_price, ozon_discount_percent FROM snap_price_details
                       WHERE shop=? AND date_msk BETWEEN ? AND ? ORDER BY date_msk, sku, slot""",
                    (shop, date_from, date_to))
    for (sku, d), group in groupby(det, lambda r: (r["sku"], r["date_msk"])):
        lst = list(group)
        last = lst[-1]
        cps = [x["customer_price"] for x in lst if x["customer_price"] is not None]
        shares = []
        for x in lst:
            sp = seller_at.get((sku, x["slot"]))
            if x["customer_price"] and sp:
                shares.append(x["customer_price"] / sp)
        sp_last = seller_at.get((sku, last["slot"]))
        rows[(sku, d)].update({
            "customer_price_eod": last["customer_price"],
            "customer_price_avg": round(sum(cps) / len(cps), 2) if cps else None,
            "buyer_share_eod": round(last["customer_price"] / sp_last, 4) if last["customer_price"] and sp_last else None,
            "buyer_share_avg": round(sum(shares) / len(shares), 4) if shares else None,
            "ozon_discount_pct_eod": last["ozon_discount_percent"],
        })

    del seller_at
    # ---- аналитика продаж ----
    for r in db.stream("""SELECT sku, date_msk, name, revenue, ordered_units, hits_view, hits_tocart, session_view,
                                 conv_tocart, position_category
                          FROM hist_analytics_sku_day WHERE shop=? AND date_msk BETWEEN ? AND ?""",
                       (shop, date_from, date_to)):
        rows[(r["sku"], r["date_msk"])].update(
            {k: r[k] for k in ("revenue", "ordered_units", "hits_view", "hits_tocart", "session_view",
                               "conv_tocart", "position_category")})
        names.setdefault(r["sku"], {"name": r["name"]})

    # ---- реклама ----
    ads = defaultdict(lambda: defaultdict(float))
    for r in db.rows("""SELECT sku, date_msk, SUM(expense) e, SUM(views) v, SUM(clicks) c, SUM(orders) o,
                               SUM(sales) s FROM hist_ad_sku_day WHERE shop=? AND date_msk BETWEEN ? AND ?
                        GROUP BY sku, date_msk""", (shop, date_from, date_to)):
        a = ads[(r["sku"], r["date_msk"])]
        a["ads_expense_cpc"] += r["e"] or 0
        a["ads_views"] += r["v"] or 0
        a["ads_clicks"] += r["c"] or 0
        a["ads_orders"] += r["o"] or 0
        a["ads_sales"] += r["s"] or 0
    _cpc_search(shop, date_from, date_to, ads)
    for r in db.rows("""SELECT COALESCE(adv_sku, sku) AS sku, date_msk, SUM(expense) e,
                               SUM(COALESCE(quantity, 1)) q,
                               SUM(COALESCE(sale_price, price)) s
                        FROM hist_ad_cpo_order WHERE shop=? AND date_msk BETWEEN ? AND ?
                        GROUP BY 1, 2""", (shop, date_from, date_to)):
        a = ads[(r["sku"], r["date_msk"])]
        a["ads_expense_cpo"] += r["e"] or 0
        a["ads_orders"] += r["q"] or 0
        a["ads_sales"] += r["s"] or 0
    # ---- заказы по выбранным схемам (отчёт заказов) ----
    schemes = config.settings().get("schemes") or ["FBO"]
    ph = ",".join("?" * len(schemes))
    for r in db.rows("""SELECT i.sku, i.date_msk,
               SUM(i.quantity) all_q,
               SUM(CASE WHEN c THEN i.quantity END) canc_q,
               SUM(CASE WHEN NOT c THEN i.quantity END) q,
               SUM(CASE WHEN NOT c THEN i.price * i.quantity END) s,
               SUM(CASE WHEN NOT c THEN i.old_price * i.quantity END) os,
               SUM(CASE WHEN NOT c AND i.customer_price > 0 THEN i.customer_price * i.quantity END) cs,
               SUM(CASE WHEN NOT c AND i.customer_price > 0 THEN i.quantity END) cq,
               SUM(CASE WHEN NOT c AND i.customer_price > 0 THEN i.price * i.quantity END) css,
               SUM(CASE WHEN NOT c AND i.customer_price > 0 AND i.old_price > 0 THEN i.old_price * i.quantity END) cos,
               SUM(CASE WHEN NOT c AND i.customer_price > 0 AND i.old_price > 0 THEN i.customer_price * i.quantity END) cso,
               SUM(CASE WHEN NOT c THEN i.payout END) pay,
               SUM(CASE WHEN NOT c THEN i.commission_amount END) com,
               SUM(CASE WHEN NOT c AND h.is_premium=1 THEN i.quantity END) prem,
               SUM(CASE WHEN NOT c AND h.is_ozon_bank=1 THEN i.quantity END) bank,
               SUM(CASE WHEN NOT c AND h.is_legal=1 THEN i.quantity END) legal
           FROM (SELECT *, COALESCE(status,'') LIKE 'cancelled%%' AS c FROM hist_posting_item
                 WHERE shop=? AND date_msk BETWEEN ? AND ? AND scheme IN (%s)) i
           LEFT JOIN hist_posting h ON h.shop=i.shop AND h.posting_number=i.posting_number
           GROUP BY i.sku, i.date_msk""" % ph, [shop, date_from, date_to] + list(schemes)):
        q = r["q"] or 0
        rd = lambda v: round(v, 2) if v is not None else None
        rows[(r["sku"], r["date_msk"])].update({
            "orders_qty": q, "orders_sum": rd(r["s"] or 0), "orders_old_sum": rd(r["os"]),
            "orders_payout": rd(r["pay"]), "orders_commission": rd(r["com"]),
            "orders_premium_qty": r["prem"] or 0, "orders_ozon_bank_qty": r["bank"] or 0,
            "orders_legal_qty": r["legal"] or 0, "orders_all_qty": r["all_q"] or 0,
            "orders_cancelled_qty": r["canc_q"] or 0,
            "orders_customer_sum": rd(r["cs"]), "orders_customer_qty": r["cq"],
            "orders_customer_seller_sum": rd(r["css"]),
            "customer_order_price_avg": rd(r["cs"] / r["cq"]) if r["cq"] and r["cs"] is not None else None,
            "customer_paid_share": rd(r["cs"] / r["css"] * 100) if r["css"] and r["cs"] is not None else None,
            "orders_customer_old_sum": rd(r["cos"]),
            "orders_ozon_discount_sum": rd(r["css"] - r["cs"]) if r["css"] and r["cs"] is not None else None,
            "orders_buyer_discount_sum": rd(r["cos"] - r["cso"]) if r["cos"] and r["cso"] is not None else None,
            "ozon_discount_orders_pct": rd((r["css"] - r["cs"]) / r["css"] * 100) if r["css"] and r["cs"] is not None else None,
            "buyer_discount_orders_pct": rd((r["cos"] - r["cso"]) / r["cos"] * 100) if r["cos"] and r["cso"] is not None else None,
            "order_price_avg": rd(r["s"] / q) if q and r["s"] is not None else None,
            "premium_share": rd((r["prem"] or 0) / q * 100) if q else None,
            "ozon_bank_share": rd((r["bank"] or 0) / q * 100) if q else None,
            "cancel_share": rd((r["canc_q"] or 0) / r["all_q"] * 100) if r["all_q"] else None,
        })

    # ---- возвраты: вычитаются из заказов того дня, когда заказ сделан (не больше заказанного) ----
    # подзапрос — по индексу отправления: возвраты всего года ради двух недель заказов не читаются
    for r in db.rows("""SELECT sku, date_msk, SUM(MIN(back, quantity)) rq, SUM(MIN(back, quantity) * price) rs
           FROM (SELECT i.sku, i.date_msk, i.quantity, i.price,
                        (SELECT SUM(rt.quantity) FROM hist_return rt WHERE rt.shop=i.shop
                         AND rt.posting_number=i.posting_number AND rt.sku=i.sku) back
                 FROM hist_posting_item i WHERE i.shop=? AND i.date_msk BETWEEN ? AND ? AND i.scheme IN (%s)
                 AND COALESCE(i.status,'') NOT LIKE 'cancelled%%')
           WHERE back IS NOT NULL GROUP BY sku, date_msk""" % ph, [shop, date_from, date_to] + list(schemes)):
        x = rows[(r["sku"], r["date_msk"])]
        x["orders_returned_qty"] = r["rq"] or 0
        x["orders_returned_sum"] = round(r["rs"] or 0, 2)
    for (sku, d), x in rows.items():
        if x.get("orders_sum") is not None:
            x.setdefault("orders_returned_qty", 0)
            x.setdefault("orders_returned_sum", 0)
            x["orders_net_sum"] = round(x["orders_sum"] - x["orders_returned_sum"], 2)

    # ---- остатки по кластерам (снимок дня) ----
    for r in db.rows("""SELECT sku, date_msk, SUM(available) a, SUM(COALESCE(transit,0)+COALESCE(requested,0)) t,
                               COUNT(DISTINCT CASE WHEN available>0 THEN cluster_id END) c, MAX(idc) idc
                        FROM snap_stock_cluster WHERE shop=? AND date_msk BETWEEN ? AND ? GROUP BY sku, date_msk""",
                     (shop, date_from, date_to)):
        rows[(r["sku"], r["date_msk"])].update({"stock_available": r["a"], "stock_transit": r["t"],
                                                "stock_clusters": r["c"], "stock_idc": r["idc"]})
    for r in db.rows("""SELECT sku, date_msk, SUM(local_qty) l, SUM(total_qty) t, SUM(overpayment) o
                        FROM hist_local_sale WHERE shop=? AND date_msk BETWEEN ? AND ? GROUP BY sku, date_msk""",
                     (shop, date_from, date_to)):
        rows[(r["sku"], r["date_msk"])].update({
            "local_qty": r["l"], "local_total_qty": r["t"], "local_overpayment": r["o"],
            "local_index": round(r["l"] / r["t"] * 100, 2) if r["t"] and r["l"] is not None else None})
    # ---- акции Озона и контент-рейтинг ----
    for r in db.rows("""SELECT sku, date_msk, COUNT(DISTINCT action_id) n, MIN(action_price) p
                        FROM snap_action_product WHERE shop=? AND date_msk BETWEEN ? AND ? AND sku IS NOT NULL
                        GROUP BY sku, date_msk""", (shop, date_from, date_to)):
        rows[(r["sku"], r["date_msk"])].update({"ozon_actions": r["n"], "action_price_min": r["p"]})
    act_days = {r["date_msk"] for r in db.rows("SELECT DISTINCT date_msk FROM snap_action WHERE shop=? "
                                               "AND date_msk BETWEEN ? AND ?", (shop, date_from, date_to))}
    for (sku, d), r in rows.items():          # акции собирались, а товара в них нет — 0, а не пусто
        if d in act_days and "ozon_actions" not in r:
            r["ozon_actions"] = 0
    _actions(shop, date_from, date_to, rows)
    for r in db.rows("""SELECT sku, date_msk, rating FROM snap_content_rating
                        WHERE shop=? AND date_msk BETWEEN ? AND ?""", (shop, date_from, date_to)):
        rows[(r["sku"], r["date_msk"])]["content_rating"] = r["rating"]
    # ---- рейтинг магазина: значение на день (или последнее известное до него) ----
    shop_vals = {}
    for name, col in (("localization_index", "shop_localization"), ("rating_review_avg_score_total", "shop_review_avg"),
                      ("rating_price_green", "shop_price_green")):
        hist = db.rows("""SELECT date_msk, value FROM hist_seller_rating WHERE shop=? AND rating=? AND date_msk<=?
                          AND value IS NOT NULL ORDER BY date_msk""", (shop, name, date_to))
        dates = [h["date_msk"] for h in hist]
        for d in _days(date_from, date_to):
            i = bisect.bisect_right(dates, d) - 1
            if i >= 0:
                shop_vals.setdefault(d, {})[col] = hist[i]["value"]
    if shop_vals:
        for (_, d), r in rows.items():
            r.update(shop_vals.get(d, {}))

    has_ads = bool(ads) or bool(db.rows("SELECT 1 FROM ad_campaigns WHERE shop=? LIMIT 1", (shop,)))
    keys = set(rows) | set(ads)
    for k in keys:
        r = rows[k]
        a = ads.get(k)
        if a is None and not has_ads:
            continue
        a = a or {}
        vals = {f: round(a.get(f, 0.0), 2) for f in ("ads_expense_cpc", "ads_expense_cpo", "ads_views",
                                                     "ads_clicks", "ads_orders", "ads_sales")}
        vals["ads_expense"] = round(vals["ads_expense_cpc"] + vals["ads_expense_cpo"], 2)
        vals["ads_expense_search"] = round(vals["ads_expense_cpo"] + a.get("cpc_search", 0.0), 2)
        vals["ads_expense_banner"] = round(vals["ads_expense_cpc"] - a.get("cpc_search", 0.0), 2)
        rev = r.get("revenue")
        vals["drr_total"] = round(vals["ads_expense"] / rev * 100, 2) if rev else None
        net = r.get("orders_net_sum")
        vals["drr_net"] = round(vals["ads_expense"] / net * 100, 2) if net and net > 0 else None
        vals["drr_ads"] = round(vals["ads_expense"] / vals["ads_sales"] * 100, 2) if vals["ads_sales"] else None
        vals["ads_share"] = round(vals["ads_sales"] / rev * 100, 2) if rev else None
        r.update(vals)

    # ---- конкуренты WB: по группе за день, одинаково в каждый SKU группы ----
    for marketplace in competitors.MARKETPLACES:
        comp = competitors.daily_stats(shop, date_from, date_to, marketplace)
        if comp:
            members = defaultdict(list)
            for r in db.rows("SELECT sku, group_key FROM sku_groups WHERE shop=? AND group_key IS NOT NULL", (shop,)):
                members[r["group_key"]].append(r["sku"])
            for (g, d), st in comp.items():
                skus = [s for s in members.get(g, []) if (s, d) in rows] or members.get(g, [])
                for sku in skus:
                    x = rows[(sku, d)]
                    ours = x.get("customer_price_eod") or x.get("seller_price_eod")
                    if marketplace == "wb":
                        x["comp_wb_in_stock"] = st["in_stock"]
                    x.update({f"comp_{marketplace}_count": st["count"], f"comp_{marketplace}_min": st["min"], f"comp_{marketplace}_median": st["median"],
                              f"comp_{marketplace}_gap_median": round((ours / st["median"] - 1) * 100, 2)
                              if ours and st["median"] else None})
    stock_ch = competitors.in_stock_change(shop, date_from, date_to)
    if stock_ch:
        members = defaultdict(list)
        for r in db.rows("SELECT sku, group_key FROM sku_groups WHERE shop=? AND group_key IS NOT NULL", (shop,)):
            members[r["group_key"]].append(r["sku"])
        for (g, d), ch in stock_ch.items():
            for sku in [s for s in members.get(g, []) if (s, d) in rows] or members.get(g, []):
                rows[(sku, d)]["comp_wb_in_stock_change"] = ch

    # ---- финансы: начисления Озона, себестоимость, налог, чистая прибыль (на дату начисления) ----
    from . import finance
    fin = finance.mart_values(shop, date_from, date_to,
                              {k: r["ads_expense"] for k, r in rows.items() if r.get("ads_expense")})
    finance.clear_stale(shop, date_from, date_to, fin)
    for k, v in fin.items():
        rows[k].update(v)

    _reviews(shop, date_to, rows, history)
    _questions(shop, date_to, rows, history)
    _orders_extra(shop, date_from, date_to, rows, schemes)
    _fin_points(shop, date_from, date_to, rows)
    _card(shop, rows, history)
    _strategy(shop, date_from, date_to, rows)

    missed = {r["d"] for r in db.rows("""SELECT DISTINCT substr(slot,1,10) AS d FROM snapshot_slots
                                         WHERE shop=? AND status='missed' AND slot BETWEEN ? AND ?""",
                                      (shop, date_from, date_to + "T99"))}
    from . import rfbs
    ex = rfbs.skus(shop)          # товары «только rFBS» в витрину не попадают
    out = []
    for (sku, d), vals in rows.items():
        if sku in ex:
            continue
        n = names.get(sku, {})
        r = {"shop": shop, "sku": sku, "date_msk": d, "product_id": n.get("product_id"),
             "offer_id": n.get("offer_id"), "name": n.get("name"), "group_key": n.get("group_key"),
             "snapshot_missed": 1 if d in missed else 0}
        vals.update(r)
        out.append(vals)
    return db.upsert("mart_daily_sku", out)


def _reviews_history(shop, date_to):
    collected = db.rows("""SELECT 1 FROM run_methods WHERE shop=? AND collector='reviews' AND status='ok' LIMIT 1""",
                        (shop,)) or db.rows("SELECT 1 FROM hist_review WHERE shop=? LIMIT 1", (shop,))
    if not collected:
        return
    days, cum = defaultdict(list), defaultdict(list)     # sku → дни; sku → (всего, сумма оценок, их число)
    tot = s = k = 0
    prev = None
    for r in db.stream("""SELECT sku, date_msk, COUNT(*) n,
                               SUM(CASE WHEN rating BETWEEN 1 AND 5 AND COALESCE(is_rating_participant, 1)=1
                                        THEN rating END) s,
                               SUM(CASE WHEN rating BETWEEN 1 AND 5 AND COALESCE(is_rating_participant, 1)=1
                                        THEN 1 ELSE 0 END) k
                        FROM hist_review WHERE shop=? AND sku IS NOT NULL AND date_msk IS NOT NULL AND date_msk<=?
                        GROUP BY sku, date_msk ORDER BY sku, date_msk""", (shop, date_to)):
        if r["sku"] != prev:
            tot = s = k = 0
            prev = r["sku"]
        tot, s, k = tot + r["n"], s + (r["s"] or 0), k + (r["k"] or 0)
        days[r["sku"]].append(r["date_msk"])
        cum[r["sku"]].append((tot, s, k, r["n"]))
    return days, cum


def _reviews(shop, date_to, rows, history):
    """Оценка товара покупателями на конец каждого дня — накопительно по дате публикации отзыва (по Москве).

    Отзывы, опубликованные позже дня, в его значения не попадают. Средняя — по отзывам, которые участвуют
    в рейтинге (is_rating_participant; неизвестно — считается участвующим). Отзывы не собираются (нет подписки) —
    колонки пустые; собираются, но у товара их нет — product_reviews = 0.
    """
    if "_reviews" not in history:
        history["_reviews"] = _reviews_history(shop, date_to)
    if history["_reviews"] is None:
        return
    days, cum = history["_reviews"]
    for (sku, d), r in rows.items():
        lst = days.get(sku) or []
        i = bisect.bisect_right(lst, d) - 1
        if i < 0:
            r.update(product_reviews=0, product_reviews_new=0, product_rating=None)
            continue
        tot, s, k, n = cum[sku][i]
        r.update(product_reviews=tot, product_reviews_new=n if lst[i] == d else 0,
                 product_rating=round(s / k, 4) if k else None)


# ---------------- с версии 1.6.0 ----------------
# Все показатели ниже за день D считаются только по тому, что известно к концу D по Москве (кроме paid_known_share —
# это полнота данных на момент пересчёта, см. словарь данных).

ELASTIC_WORDS = ("эластичн", "elastic")


def _is_elastic(title, action_type):
    t = ("%s %s" % (title or "", action_type or "")).lower()
    return any(w in t for w in ELASTIC_WORDS)


def _actions(shop, date_from, date_to, rows):
    """action_days, boost_max, elastic_boost — по снимкам товаров в акциях (snap_action_product).

    Дни подряд считаются по календарю; день, в который акции не собирались вовсе (программа была выключена),
    серию не обрывает, если товар был в акции до и после него. В дни без снимка акций колонки пустые.
    """
    collected = sorted({r["date_msk"] for r in db.rows(
        "SELECT DISTINCT date_msk FROM snap_action WHERE shop=? AND date_msk<=?", (shop, date_to))})
    if not collected:
        return
    part = defaultdict(set)              # sku → дни участия (вся история до date_to — для серии)
    day_vals = {}
    for r in db.rows("""SELECT p.sku, p.date_msk, MAX(p.current_boost) b,
                               MAX(CASE WHEN COALESCE(p.price_min_elastic, 0) > 0 OR COALESCE(p.price_max_elastic, 0) > 0
                                        THEN 1 ELSE 0 END) ef,
                               GROUP_CONCAT(COALESCE(a.title, '') || ' ' || COALESCE(a.action_type, ''), '|') t
                        FROM snap_action_product p
                        LEFT JOIN snap_action a ON a.shop=p.shop AND a.date_msk=p.date_msk AND a.action_id=p.action_id
                        WHERE p.shop=? AND p.date_msk<=? AND p.sku IS NOT NULL
                        GROUP BY p.sku, p.date_msk""", (shop, date_to)):
        part[r["sku"]].add(r["date_msk"])
        if r["date_msk"] >= date_from:
            el = 1 if r["ef"] or any(_is_elastic(x, None) for x in (r["t"] or "").split("|")) else 0
            day_vals[(r["sku"], r["date_msk"])] = (r["b"], el)
    coll = set(collected)
    for (sku, d), r in rows.items():
        if d not in coll:
            continue
        days = part.get(sku) or set()
        if d not in days:
            r.update(action_days=0, boost_max=None, elastic_boost=0)
            continue
        n, gap, cur = 0, 0, date.fromisoformat(d)
        while True:
            k = cur.isoformat()
            if k in days:
                n += 1 + gap        # пропуск между двумя днями в акции считается днями в акции
                gap = 0
            elif k in coll or k < collected[0]:
                break
            else:
                gap += 1
            cur -= timedelta(days=1)
        b, el = day_vals.get((sku, d), (None, 0))
        r.update(action_days=n, boost_max=b, elastic_boost=el)


def _cpc_search(shop, date_from, date_to, ads):
    """Расход «оплаты за клик» в кампаниях с размещением «поиск» (PLACEMENT_TOP_PROMOTION) → ads[...]['cpc_search'].

    Размещение берётся из снимка кампаний (ad_campaigns) на этот день или раньше; если раньше снимков нет —
    из самого раннего (размещение кампании обычно не меняется)."""
    camps = defaultdict(list)
    for r in db.rows("""SELECT campaign_id, date_msk, placement FROM ad_campaigns WHERE shop=?
                        ORDER BY date_msk""", (shop,)):
        camps[r["campaign_id"]].append((r["date_msk"], r["placement"] or ""))
    if not camps:
        return
    dates = {k: [x[0] for x in lst] for k, lst in camps.items()}
    for r in db.rows("""SELECT sku, date_msk, campaign_id, SUM(expense) e FROM hist_ad_sku_day
                        WHERE shop=? AND date_msk BETWEEN ? AND ? GROUP BY sku, date_msk, campaign_id""",
                     (shop, date_from, date_to)):
        lst = camps.get(r["campaign_id"])
        if not lst or not r["e"]:
            continue
        i = bisect.bisect_right(dates[r["campaign_id"]], r["date_msk"]) - 1
        placement = lst[max(i, 0)][1]
        if "TOP_PROMOTION" in placement.upper():
            ads[(r["sku"], r["date_msk"])]["cpc_search"] += r["e"]


def _questions_history(shop, date_to):
    collected = db.rows("""SELECT 1 FROM run_methods WHERE shop=? AND collector='questions' AND status='ok' LIMIT 1""",
                        (shop,)) or db.rows("SELECT 1 FROM hist_question WHERE shop=? LIMIT 1", (shop,))
    if not collected:
        return
    days, cum = defaultdict(list), defaultdict(list)
    for r in db.stream("""SELECT sku, date_msk, COUNT(*) n FROM hist_question
                        WHERE shop=? AND sku IS NOT NULL AND date_msk IS NOT NULL AND date_msk<=?
                        GROUP BY sku, date_msk ORDER BY sku, date_msk""", (shop, date_to)):
        prev = cum[r["sku"]][-1][0] if cum[r["sku"]] else 0
        days[r["sku"]].append(r["date_msk"])
        cum[r["sku"]].append((prev + r["n"], r["n"]))
    return days, cum


def _questions(shop, date_to, rows, history):
    """Вопросы покупателей на конец дня и новые за день — накопительно по дате публикации (как отзывы)."""
    if "_questions" not in history:
        history["_questions"] = _questions_history(shop, date_to)
    if history["_questions"] is None:
        return
    days, cum = history["_questions"]
    for (sku, d), r in rows.items():
        lst = days.get(sku) or []
        i = bisect.bisect_right(lst, d) - 1
        if i < 0:
            r.update(questions_total=0, questions_new=0)
        else:
            r.update(questions_total=cum[sku][i][0], questions_new=cum[sku][i][1] if lst[i] == d else 0)


def _orders_extra(shop, date_from, date_to, rows, schemes):
    """По заказам выбранных схем: action_units_share, paid_known_share, multi_item_share, top_cluster_share,
    clusters_to_count. Всё, кроме paid_known_share, — по всем заказам дня, включая отменённые: состав заказа,
    акции и кластер известны в момент заказа, а отмена — позже."""
    ph = ",".join("?" * len(schemes))
    since = (date.fromisoformat(date_from) - timedelta(days=28)).isoformat()
    items = db.tuples("""SELECT i.sku, i.date_msk, i.posting_number, i.quantity q, i.actions, i.customer_price cp,
                              COALESCE(i.status,'') LIKE 'cancelled%%' AS c,
                              COALESCE(h.order_number, i.order_number, i.posting_number) AS ord, h.items, h.cluster_to
                       FROM hist_posting_item i
                       LEFT JOIN hist_posting h ON h.shop=i.shop AND h.posting_number=i.posting_number
                       WHERE i.shop=? AND i.scheme IN (%s) AND i.date_msk BETWEEN ? AND ? ORDER BY ord""" % ph,
                    [shop] + list(schemes) + [since, date_to])
    day = defaultdict(lambda: defaultdict(float))
    clusters = defaultdict(lambda: defaultdict(float))
    # Считаем все отправления одного заказа вместе. В памяти только этот заказ.
    for _, group in groupby(items, itemgetter(7)):
        order = list(group)
        multi = None
        for sku, d, _posting, qty, actions, cp, cancelled, _, count, cluster in order:
            q = float(qty or 1)
            k = (sku, d)
            if cluster:
                clusters[k][cluster] += q
            if d < date_from:
                continue
            # От предыдущих 28 дней нужны только кластеры. У смешанного заказа учитываем все отправления.
            if multi is None:
                if len(order) == 1:
                    multi = q > 1 or float(count or 0) > 1
                else:
                    heads = {r[2]: float(r[8] or 0) for r in order}
                    multi = sum(float(r[3] or 1) for r in order) > 1 or sum(heads.values()) > 1
            a = day[k]
            a["all"] += q
            if is_real_action(actions):
                a["act"] += q
            if multi:
                a["multi"] += q
            if not cancelled:
                a["live"] += q
                if cp and cp > 0:
                    a["paid"] += q
    hist = defaultdict(list)                                  # sku → дни с кластерами (для окна 28 дней)
    for (sku, d) in clusters:
        hist[sku].append(d)
    for lst in hist.values():
        lst.sort()
    for k, a in day.items():
        sku, d = k
        x = rows[k]
        pct = lambda n, m: round(n / m * 100, 2) if m else None   # noqa: E731
        x.update(action_units_share=pct(a["act"], a["all"]), multi_item_share=pct(a["multi"], a["all"]),
                 paid_known_share=pct(a["paid"], a["live"]))
        today = clusters.get(k) or {}
        x["clusters_to_count"] = len(today)
        lst = hist.get(sku) or []
        d0 = (date.fromisoformat(d) - timedelta(days=28)).isoformat()
        past = defaultdict(float)
        for dd in lst[bisect.bisect_left(lst, d0):bisect.bisect_left(lst, d)]:
            for cl, q in clusters[(sku, dd)].items():
                past[cl] += q
        if past and today:
            top = max(past.items(), key=lambda kv: (kv[1], kv[0]))[0]
            x["top_cluster_share"] = pct(today.get(top, 0.0), sum(today.values()))


def _fin_points(shop, date_from, date_to, rows):
    """Баллы за скидки (bonus) и партнёрские программы (coinvestment) по начислениям — на дату начисления."""
    for r in db.rows("""SELECT sku, date_msk, SUM(CASE WHEN kind='bonus' THEN amount ELSE 0 END) b,
                               SUM(CASE WHEN kind='coinvestment' THEN amount ELSE 0 END) c
                        FROM hist_accrual WHERE shop=? AND date_msk BETWEEN ? AND ? AND sku IS NOT NULL
                          AND kind IN ('bonus', 'coinvestment') GROUP BY sku, date_msk""", (shop, date_from, date_to)):
        try:
            sku = int(r["sku"])
        except (TypeError, ValueError):
            continue
        rows[(sku, r["date_msk"])].update(fin_points=round(r["b"] or 0, 2), fin_partner=round(r["c"] or 0, 2))


def _card_history(shop):
    from .perfreport import ru_date
    created = {}
    for r in db.rows("""SELECT s.sku, p.created_at FROM dim_sku s JOIN dim_product p
                          ON p.shop=s.shop AND p.product_id=s.product_id WHERE s.shop=? AND p.created_at IS NOT NULL
                        UNION SELECT sku, created_at FROM dim_product WHERE shop=? AND sku IS NOT NULL
                          AND created_at IS NOT NULL""", (shop, shop)):
        d = ru_date(r["created_at"])
        if d and (r["sku"] not in created or d < created[r["sku"]]):
            created[r["sku"]] = d
    first = {}
    for r in db.rows("""SELECT sku, MIN(date_msk) d FROM snap_stock_cluster WHERE shop=? AND available>0 GROUP BY sku
                        UNION ALL
                        SELECT sku, MIN(date_msk) d FROM hist_posting_item WHERE shop=? AND scheme='FBO'
                          AND date_msk IS NOT NULL GROUP BY sku""", (shop, shop)):
        if r["d"] and (r["sku"] not in first or r["d"] < first[r["sku"]]):
            first[r["sku"]] = r["d"]
    return created, first


def _card(shop, rows, history):
    """card_age_days — от даты создания карточки; in_stock_since — первый остаток FBO или заказ FBO (не позже дня)."""
    if "_card" not in history:
        history["_card"] = _card_history(shop)
    created, first = history["_card"]
    for (sku, d), r in rows.items():
        c = created.get(sku)
        if c and c <= d:
            r["card_age_days"] = (date.fromisoformat(d) - date.fromisoformat(c)).days
        f = first.get(sku)
        if f and f <= d:
            r["in_stock_since"] = f


def _strategy(shop, date_from, date_to, rows):
    """pricing_strategy — в дни, когда сбор стратегий прошёл: none или «тип: название» включённой стратегии."""
    from .perfreport import ru_date
    days = {ru_date(r["started_at"]) for r in db.rows(
        """SELECT started_at FROM run_methods WHERE shop=? AND collector='pricing_strategy' AND status='ok'""", (shop,))}
    snap = {}
    for r in db.rows("""SELECT sku, date_msk, strategy_type, strategy_name, enabled FROM snap_pricing_strategy
                        WHERE shop=? AND date_msk BETWEEN ? AND ? AND sku IS NOT NULL""", (shop, date_from, date_to)):
        days.add(r["date_msk"])
        if r["enabled"]:
            snap[(r["sku"], r["date_msk"])] = "%s: %s" % (r["strategy_type"] or "?", r["strategy_name"] or "")
    for (sku, d), r in rows.items():
        if d in days:
            r["pricing_strategy"] = snap.get((sku, d), "none")


def scheme_filter(schemes, alias="mart_daily_sku"):
    """Условие «товар хоть раз продавался по выбранным схемам» (по таблице отправлений).

    Для магазина, по которому отправления по этим схемам ещё не собирались, фильтр не применяется —
    иначе до первого сбора заказов список товаров был бы пустым. Возвращает (sql, args, магазины без данных).
    """
    if not schemes:
        return "", [], []
    ph = ",".join("?" * len(schemes))
    have = {r["shop"] for r in db.rows("SELECT DISTINCT shop FROM hist_posting_item WHERE scheme IN (%s)" % ph,
                                       list(schemes))}
    all_shops = {r["shop"] for r in db.rows("SELECT DISTINCT shop FROM mart_daily_sku")}
    if not have:
        return "", [], sorted(all_shops)
    sql = (""" AND ({a}.shop NOT IN ({h}) OR EXISTS (SELECT 1 FROM hist_posting_item p
               WHERE p.shop={a}.shop AND p.sku={a}.sku AND p.scheme IN ({ph})
               AND COALESCE(p.status,'') NOT LIKE 'cancelled%'))""".format(a=alias, h=",".join("?" * len(have)), ph=ph))
    return sql, sorted(have) + list(schemes), sorted(all_shops - have)


def series(shop, metric, date_from, date_to, skus=None, group=None, schemes=None):
    """Данные для графика и таблицы: по каждому товару {дата: значение} и итог, плюс строка «Итого»."""
    mid, _, _, agg = METRIC_BY_ID[metric]
    ratio = isinstance(agg, tuple)
    cols = "%s AS v" % mid + (", %s AS n, %s AS d" % (agg[1], agg[2]) if ratio else "")
    q = """SELECT shop, sku, offer_id, name, group_key, date_msk, %s FROM mart_daily_sku
           WHERE date_msk BETWEEN ? AND ?""" % cols
    args = [date_from, date_to]
    if shop:
        q += " AND shop=?"
        args.append(shop)
    if group:
        q += " AND group_key=?"
        args.append(group)
    if skus:
        q += " AND sku IN (%s)" % ",".join("?" * len(skus))
        args += [int(s) for s in skus]
    fsql, fargs, no_data = scheme_filter(schemes)
    q += fsql
    args += fargs
    rows = db.stream(q + " ORDER BY shop, sku, date_msk", args)
    # сегодняшний день (по Москве) ещё не закончен: расход на рекламу идёт и ночью, а заказов ночью мало,
    # поэтому ДРР и доли за неполный день завышены. У отношений (ДРР, доли, средние цены) его не берём в «итого
    # за период», если есть полные дни; суммы (₽, шт) считают его как есть — «на сейчас». Отметка partial —
    # интерфейс рисует день отдельно.
    today = config.now_msk().strftime("%Y-%m-%d")
    today_parts = []
    items = {}
    day_parts = defaultdict(list)
    grp_parts = defaultdict(lambda: defaultdict(list))   # (магазин, группа) → дата → части
    grp_skus = defaultdict(set)
    for r in rows:
        key = "%s:%s" % (r["shop"], r["sku"])
        it = items.setdefault(key, {"key": key, "shop": r["shop"], "sku": r["sku"], "offer_id": r["offer_id"],
                                    "name": r["name"], "group": r["group_key"], "values": {}, "_p": []})
        if r["v"] is not None:
            it["values"][r["date_msk"]] = r["v"]
        part = (r["n"], r["d"]) if ratio else r["v"]
        if ratio and r["date_msk"] == today:
            today_parts.append((it, part))
        else:
            it["_p"].append(part)
        day_parts[r["date_msk"]].append(part)
        if r["group_key"]:
            grp_parts[(r["shop"], r["group_key"])][r["date_msk"]].append(part)
            grp_skus[(r["shop"], r["group_key"])].add(r["sku"])

    partial = {"date": today, "until": _data_until(shop, today)} if today in day_parts else None
    skip = today if partial and ratio and len(day_parts) > 1 else None
    if not skip:
        for it, part in today_parts:
            it["_p"].append(part)
    level = agg == "level"

    def day_total(parts):
        if level:
            vals = [p for p in parts if p is not None]
            return sum(vals) if vals else None
        return total(parts)

    def period_total(by_day):
        if level:      # остаток: в среднем за день от суммы по товарам
            vals = [day_total(ps) for d, ps in by_day.items() if d != skip]
            vals = [v for v in vals if v is not None]
            return sum(vals) / len(vals) if vals else None
        return total(p for d, ps in by_day.items() if d != skip for p in ps)

    def total(parts):
        if ratio:
            n = d = 0
            for num, den in parts:
                n += num or 0
                d += den or 0
            return round(n / d * (agg[3] if len(agg) > 3 else 100), 2) if d else None
        value = count = 0
        for part in parts:
            if part is not None:
                value += part
                count += 1
        if not count:
            return None
        return value if agg == "sum" else value / count

    out = []
    for it in items.values():
        it["total"] = total(it.pop("_p"))
        out.append(it)
    dates = list(_days(date_from, date_to))
    summary = {"values": {d: day_total(day_parts[d]) for d in dates if d in day_parts},
               "total": period_total(day_parts)}
    summary["values"] = {d: v for d, v in summary["values"].items() if v is not None}
    # группа одной линией: считается так же, как «Итого», но по товарам группы
    groups = []
    for (gshop, gkey), by_day in sorted(grp_parts.items()):
        vals = {d: day_total(by_day[d]) for d in dates if d in by_day}
        groups.append({"key": "g:%s:%s" % (gshop, gkey), "shop": gshop, "group": gkey, "is_group": True,
                       "count": len(grp_skus[(gshop, gkey)]), "skus": sorted(grp_skus[(gshop, gkey)]),
                       "values": {d: v for d, v in vals.items() if v is not None},
                       "total": period_total(by_day)})
    if shop:
        no_data = [x for x in no_data if x == shop]
    return {"metric": metric, "dates": dates, "items": out, "summary": summary, "groups": groups,
            "schemes": list(schemes or []), "schemes_unknown": no_data, "partial": partial,
            "partial_excluded": bool(skip)}


def _key_filter(keys):
    """Условие по выбранным в «Аналитике» товарам («магазин:SKU») и группам («g:магазин:группа»)."""
    parts, args = [], []
    for k in keys:
        if k.startswith("g:"):
            _, kshop, group = k.split(":", 2)
            parts.append("(shop=? AND group_key=?)")
            args += [kshop, group]
        else:
            kshop, sku = k.rsplit(":", 1)
            parts.append("(shop=? AND sku=?)")
            args += [kshop, int(sku)]
    return " AND (%s)" % " OR ".join(parts), args


def overview(shop, metrics, date_from, date_to, keys=None, schemes=None):
    """Плитки «Аналитики»: по каждому показателю итог за период, значения по дням и сравнение с прошлым периодом.

    Итог считается так же, как «Итого» в series. Сравнение — по полным дням: сегодняшний день не берётся, прошлый
    период — столько же дней прямо перед началом. Если за прошлый период данных заметно меньше, сравнения нет.
    """
    today = config.now_msk().strftime("%Y-%m-%d")
    yesterday = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    cmp_to = min(date_to, yesterday)
    d0 = datetime.strptime(date_from, "%Y-%m-%d")
    n_days = max(0, (datetime.strptime(cmp_to, "%Y-%m-%d") - d0).days + 1)
    prev_from = (d0 - timedelta(days=n_days)).strftime("%Y-%m-%d")
    defs = [(m, METRIC_BY_ID[m][3]) for m in metrics]
    cols = sorted({c for m, agg in defs for c in (agg[1:3] if isinstance(agg, tuple) else (m,))})
    q = "SELECT date_msk%s FROM mart_daily_sku WHERE date_msk BETWEEN ? AND ?" % "".join(", " + c for c in cols)
    args = [prev_from, date_to]
    if shop:
        q += " AND shop=?"
        args.append(shop)
    if keys:
        ksql, kargs = _key_filter(keys)
        q += ksql
        args += kargs
    fsql, fargs, _ = scheme_filter(schemes)
    # показатель → день → [сумма, сумма знаменателя, сколько значений]
    acc = {m: {} for m in metrics}
    seen = set()
    positions = {col: i for i, col in enumerate(cols, 1)}
    fields = [(acc[m], positions[agg[1]], positions[agg[2]]) if isinstance(agg, tuple)
              else (acc[m], positions[m], None) for m, agg in defs]
    for r in db.tuples(q + fsql, args + fargs):
        day = r[0]
        seen.add(day)
        for by_day, i, j in fields:
            num, den = r[i], r[j] if j else None
            if num is None and den is None:
                continue
            a = by_day.get(day)
            if a is None:
                a = by_day[day] = [0, 0, 0]
            a[0] += num or 0
            a[1] += den or 0
            a[2] += 1

    def value(agg, a):
        if isinstance(agg, tuple):
            return round(a[0] / a[1] * (agg[3] if len(agg) > 3 else 100), 2) if a[1] else None
        if not a[2]:
            return None
        return a[0] / a[2] if agg == "avg" else a[0]

    def total(agg, parts):
        if agg == "level":
            return sum(a[0] for a in parts) / len(parts) if parts else None
        return value(agg, [sum(a[i] for a in parts) for i in range(3)])

    out = {}
    current = [d for d in seen if d >= date_from]
    for m, agg in defs:
        by_day = acc[m]
        skip = today if isinstance(agg, tuple) and today in current and len(current) > 1 else None
        values = {d: value(agg, by_day[d]) for d in sorted(by_day) if d >= date_from}
        cur = [d for d in by_day if date_from <= d <= cmp_to]
        prev = [d for d in by_day if d < date_from]
        enough = cur and len(prev) >= 0.9 * len(cur)
        out[m] = {"total": total(agg, [a for d, a in by_day.items() if d >= date_from and d != skip]),
                  "values": {d: v for d, v in values.items() if v is not None},
                  "cmp": total(agg, [by_day[d] for d in cur]) if enough else None,
                  "prev": total(agg, [by_day[d] for d in prev]) if enough else None}
    return {"metrics": out, "days": n_days, "prev_from": prev_from if n_days else None,
            "prev_to": (d0 - timedelta(days=1)).strftime("%Y-%m-%d") if n_days else None}


def _data_until(shop, day):
    """До какого времени (по Москве, ЧЧ:ММ) собраны заказы за день: последняя запись отправлений этого дня."""
    q = "SELECT MAX(collected_at) t FROM hist_posting_item WHERE date_msk=?"
    args = [day]
    if shop:
        q += " AND shop=?"
        args.append(shop)
    r = db.rows(q, args)
    t = r[0]["t"] if r else None
    try:
        return datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(config.MSK).strftime("%H:%M") if t else None
    except ValueError:
        return None


def day_summary(day):
    """Сводка по магазинам за день и за тот же день неделей раньше — для «Обзора».

    Заказы — по выбранным схемам (из отправлений), если их нет — по аналитике продаж.
    Доля «цена покупателя / цена продавца» — по заказам (сколько заплатили покупатели, если Озон это
    указал в отправлениях), иначе по снимкам цены Premium Pro: средняя по товарам, взвешенная по
    заказанным штукам (если заказов нет — простое среднее по товарам с ценой покупателя).
    """
    # источник заказов выбирается один для обоих дней, иначе сравнение «неделю назад» нечестное
    with_postings = {r["shop"] for r in db.rows("SELECT DISTINCT shop FROM hist_posting_item")}

    def one(d):
        rows = db.rows("""SELECT shop,
              SUM(COALESCE(orders_qty,0)) AS oq, SUM(COALESCE(orders_sum,0)) AS os,
              SUM(COALESCE(ordered_units,0)) AS ou, SUM(COALESCE(revenue,0)) AS rv,
              SUM(COALESCE(ads_expense,0)) AS ad,
              SUM(buyer_share_avg*COALESCE(orders_qty,0)) AS bsw, SUM(CASE WHEN buyer_share_avg IS NOT NULL THEN COALESCE(orders_qty,0) END) AS bsn,
              SUM(buyer_share_avg*COALESCE(ordered_units,0)) AS bsw2, SUM(CASE WHEN buyer_share_avg IS NOT NULL THEN COALESCE(ordered_units,0) END) AS bsn2,
              AVG(buyer_share_avg) AS bsa,
              SUM(orders_customer_sum) AS cs, SUM(orders_customer_seller_sum) AS css,
              SUM(stock_available) AS st, COUNT(*) AS n
            FROM mart_daily_sku WHERE date_msk=? GROUP BY shop""", (d,))
        out = {}
        for r in rows:
            post = r["shop"] in with_postings
            qty = r["oq"] if post else r["ou"]
            amount = r["os"] if post else r["rv"]
            w, n = (r["bsw"], r["bsn"]) if post else (r["bsw2"], r["bsn2"])
            share = w / n if n else r["bsa"]
            if post and r["css"]:       # сколько реально заплатили покупатели в заказах — точнее снимков цены
                share = r["cs"] / r["css"]
            out[r["shop"]] = {
                "orders_qty": qty, "orders_sum": round(amount, 2),
                "orders_src": "postings" if post else "analytics",
                "ads_expense": round(r["ad"] or 0, 2),
                "drr": round((r["ad"] or 0) / amount * 100, 2) if amount else None,
                "buyer_share": round(share, 4) if share is not None else None,
                "stock": r["st"], "rows": r["n"],
            }
        return out
    prev = (date.fromisoformat(day) - timedelta(days=7)).isoformat()
    return {"date": day, "prev_date": prev, "cur": one(day), "prev": one(prev)}
