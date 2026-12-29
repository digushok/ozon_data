"""Пробный режим: по одному запросу к каждому нужному методу.

Показывает, хватает ли прав у ключей, и сам определяет возможности магазина:
  seller            — ключ Seller API работает;
  premium, premium_plus — флаги из /v1/rating/summary;
  premium_pro       — открывается /v1/product/prices/details (цена покупателя);
  analytics_full    — /v1/analytics/data отдаёт показы и позицию (Premium Plus или Premium Pro);
  reviews           — открываются отзывы (подписка «Управление отзывами» или Premium Pro);
  questions         — открываются вопросы покупателей (/v1/question/list, по документации — Premium Plus);
  ads, ads_cpc, ads_cpo, ads_banner — Performance API и какие типы кампаний есть;
  wb_public         — открывается карточка товара WB (цены конкурентов); если нет — skipped, не ошибка.
Ничего не меняет в магазине — только читает.
"""
import logging
from datetime import timedelta

from . import config, db, shops
from .clients import PerformanceClient, SellerClient, WbClient
from .http import ApiError

log = logging.getLogger("ozondata.probe")


def _days(n):
    return (config.now_msk() - timedelta(days=n)).strftime("%Y-%m-%d")


def _seller_probes(ctx):
    """(блок, метод, глагол, тело или функция, имя возможности или None)."""
    y = _days(1)
    since = (config.now_utc() - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    to = config.iso(config.now_utc())
    sku = ctx.get("sku")
    skus = [str(sku)] if sku else []
    return [
        ("Ключ", "/v1/roles", "POST", {}, None),
        ("Кабинет", "/v1/seller/info", "POST", {}, None),
        ("Товары", "/v3/product/list", "POST", {"filter": {"visibility": "ALL"}, "last_id": "", "limit": 1}, None),
        ("Товары", "/v3/product/info/list", "POST", {"sku": skus}, None),
        ("Товары", "/v1/product/rating-by-sku", "POST", {"skus": skus}, None),
        ("Товары", "/v1/description-category/tree", "POST", {"language": "DEFAULT"}, None),
        ("Цены", "/v5/product/info/prices", "POST", {"cursor": "", "filter": {"visibility": "ALL"}, "limit": 1}, None),
        ("Цены", "/v1/product/prices/details", "POST", {"skus": skus}, "premium_pro"),
        ("Цены", "/v1/pricing-strategy/list", "POST", {"page": 1, "limit": 1}, None),
        ("Акции", "/v1/actions", "GET", None, None),
        ("Акции", "/v1/seller-actions/list", "POST", {"limit": 1}, None),
        ("Заказы FBO", "/v3/posting/fbo/list", "POST",
         {"cursor": "", "filter": {"since": since, "to": to}, "limit": 1, "with": {"financial_data": True, "analytics_data": True}}, None),
        ("Заказы FBS", "/v4/posting/fbs/list", "POST",
         {"filter": {"since": since, "to": to}, "limit": 1}, None),
        ("Заказы FBO", "/v1/report/list", "POST", {"page": 1, "page_size": 1, "report_type": "SELLER_POSTINGS"}, None),
        ("Финансы", "/v1/finance/accrual/types", "POST", {}, None),
        ("Финансы", "/v1/finance/accrual/by-day", "POST", {"date": y, "last_id": ""}, None),
        ("Финансы", "/v1/report/finance/realization/list", "POST",
         {"from": _days(30), "to": y}, None),          # не больше 31 дня
        ("Финансы", "/v1/finance/realization/by-day", "POST",
         {"day": int(y[8:10]), "month": int(y[5:7]), "year": int(y[:4])}, None),
        ("Аналитика", "/v1/analytics/data", "POST",
         {"date_from": _days(7), "date_to": y, "dimension": ["sku", "day"],
          "metrics": ["ordered_units", "hits_view", "position_category"], "limit": 1, "offset": 0}, "analytics_full"),
        ("Остатки", "/v1/analytics/stocks", "POST", {"skus": skus}, None),
        ("Остатки", "/v1/analytics/turnover/stocks", "POST", {"limit": 1, "offset": 0}, None),
        ("Остатки", "/v1/product/info/stocks-by-warehouse/fbo", "POST", {"limit": 1, "skus": skus}, None),
        ("Остатки", "/v1/analytics/local-sale/items-clusters/info", "POST",
         {"filter": {"period": {"from": _days(7), "to": y}, "skus": skus or ["0"], "delivery_schema": "ALL"}, "limit": 1}, None),
        ("Остатки", "/v1/cluster/list", "POST", {"cluster_type": "CLUSTER_TYPE_OZON"}, None),
        ("Остатки", "/v1/warehouse/ozon/list", "POST", {"warehouse_types": ["FULL_FILLMENT"]}, None),
        ("Поставки", "/v3/supply-order/list", "POST",
         {"filter": {"states": ["COMPLETED", "IN_TRANSIT", "READY_TO_SUPPLY"]}, "limit": 1,
          "sort_by": "ORDER_CREATION", "sort_dir": "DESC"}, None),
        # состав и акт — по первой заявке из списка (если заявок нет — пропуск, а не ошибка)
        ("Поставки", "/v3/supply-order/get", "POST",
         lambda: {"order_ids": [str(ctx["supply_order_id"])]} if ctx.get("supply_order_id") else None, None),
        ("Поставки", "/v1/supply-order/bundle", "POST",
         lambda: {"bundle_ids": [ctx["bundle_id"]], "limit": 1} if ctx.get("bundle_id") else None, None),
        ("Поставки", "/v1/supply-order/act/product/get", "POST",
         lambda: {"supply_id": ctx["supply_id"]} if ctx.get("supply_id") else None, None),
        ("Возвраты", "/v1/returns/list", "POST",
         {"filter": {"return_schema": "FBO", "logistic_return_date": {"time_from": since, "time_to": to}}, "limit": 1},
         None),
        ("Списанные товары", "/v1/analytics/decommissioned-goods", "POST",
         {"filter": {"date_from": since, "date_to": to, "delivery_schema": "FBO"}, "page": 1, "page_size": 1}, None),
        ("Рейтинг", "/v1/rating/summary", "POST", {}, None),
        ("Рейтинг", "/v1/rating/history", "POST", lambda: {
            "date_from": _days(14) + "T00:00:00Z", "date_to": y + "T00:00:00Z",
            "ratings": ctx.get("ratings") or ["rating_price"], "with_premium_scores": False}, None),
        ("Отзывы", "/v2/review/count", "POST", {}, "reviews"),
        ("Отзывы", "/v2/review/list", "POST",
         {"filters": {"status": "ALL", "published_from": since, "published_to": to}, "limit": 20,
          "sort_dir": "ASC", "last_id": ""}, "reviews"),
        ("Вопросы", "/v1/question/list", "POST",
         {"filter": {"status": "ALL", "date_from": since, "date_to": to}, "limit": 10, "sort_dir": "ASC",
          "last_id": ""}, "questions"),
    ]


def _status_of(e):
    if isinstance(e, ApiError):
        if e.no_access:
            return "no_access"
        if e.status == 0 and "не заданы" in e.message:
            return "not_configured"
    return "error"


def run(shop, opener=None, save_raw=True, on_step=None):
    """Проверить один магазин. Возвращает {'caps': {...}, 'results': [...], 'key_expires_at': ...}.
    on_step(сделано, всего, что проверяется) — для шкалы в «Настройках»."""
    code = shop["code"]
    seller = SellerClient(shop, opener=opener, save_raw=save_raw)
    caps = {"seller": False, "premium": False, "premium_plus": False, "premium_pro": False,
            "analytics_full": False, "reviews": False, "questions": False, "ads": False, "ads_cpc": False,
            "ads_cpo": False, "ads_banner": False}
    results, ctx, extra = [], {}, {}
    stamp = config.iso(config.now_utc())

    try:
        total = len(list(_seller_probes(dict(ctx)))) + 1 + 6
    except Exception:
        total = 30

    def record(api, block, method, status, http_status, message):
        results.append({"shop": code, "api": api, "method": method, "block": block, "seq": len(results),
                        "status": status,
                        "http_status": http_status, "message": (message or "")[:500], "collected_at": stamp})
        if on_step:
            on_step(min(len(results), total - 1), total, block)

    # SKU для запросов, которым он нужен
    if seller.configured:
        try:
            r = seller.post("/v3/product/list", {"filter": {"visibility": "ALL"}, "last_id": "", "limit": 1})
            items = (r.get("result") or {}).get("items") or []
            if items:
                info = seller.post("/v3/product/info/list", {"product_id": [str(items[0]["product_id"])]})
                its = info.get("items") or []
                ctx["sku"] = its[0].get("sku") if its else items[0].get("sku")
        except ApiError:
            pass
        try:
            s = seller.post("/v1/rating/summary", {})
            caps["premium"] = bool(s.get("premium"))
            caps["premium_plus"] = bool(s.get("premium_plus"))
            ctx["ratings"] = [i.get("rating") for g in s.get("groups") or [] for i in g.get("items") or []
                              if i.get("rating")][:20]
        except ApiError:
            pass

    for block, method, verb, body, cap in _seller_probes(ctx):
        if callable(body):
            body = body()
            if body is None:
                record("seller", block, method, "skipped", None, "нечего проверить: заявок на поставку нет")
                continue
        try:
            if verb == "GET":
                r = seller.get(method, retries=2)
            else:
                r = seller.post(method, body, retries=2)
            msg = ""
            if method == "/v1/roles":
                caps["seller"] = True
                extra["key_expires_at"] = r.get("expires_at")
                extra["roles"] = [x.get("name") for x in r.get("roles") or []]
                msg = "ключ действует до %s; роли: %s" % (r.get("expires_at"), ", ".join(extra["roles"]))
            if method == "/v3/supply-order/list":
                ctx["supply_order_id"] = (r.get("order_ids") or [None])[0]
            if method == "/v3/supply-order/get":
                sup = [x for o in r.get("orders") or [] for x in o.get("supplies") or []]
                ctx["bundle_id"] = next((x.get("bundle_id") for x in sup if x.get("bundle_id")), None)
                ctx["supply_id"] = next((x.get("supply_id") for x in sup if x.get("supply_id")), None)
            if cap:
                caps[cap] = True
            record("seller", block, method, "ok", 200, msg)
        except ApiError as e:
            record("seller", block, method, _status_of(e), e.status or None, e.message)

    if not caps["seller"] and any(r["status"] == "ok" for r in results):
        caps["seller"] = True
    # Premium Pro даёт и полную аналитику
    if caps["premium_pro"]:
        caps["analytics_full"] = True

    # ---- открытая карточка WB (цены конкурентов) ----
    from .ozon_card import OzonCardClient
    caps["ozon_public"] = False
    sample = db.rows("""SELECT article FROM dim_competitor WHERE shop=? AND marketplace='ozon'
                        AND COALESCE(active,1)=1 LIMIT 1""", (code,))
    if sample:
        status = OzonCardClient(opener=opener).detail(sample[0]["article"])["status"]
        ok = status == "ok"
        caps["ozon_public"] = ok
        record("ozon_public", "Конкуренты Ozon", "www.ozon.ru/product/", "ok" if ok else "skipped",
               200 if ok else None, "Публичная карточка Ozon: " + status)

    caps["wb_public"] = False
    wb = WbClient(shop, opener=opener, save_raw=save_raw)
    arts = db.rows("SELECT article FROM dim_competitor WHERE marketplace='wb' ORDER BY shop=? DESC LIMIT 1", (code,))
    nm = arts[0]["article"] if arts else "1"
    try:
        got = wb.detail([nm], retries=1)
        caps["wb_public"] = True
        record("wb_public", "Конкуренты WB", "card.wb.ru /cards/detail", "ok", 200,
               "карточка %s: %s" % (nm, "найдена" if got else "пусто (артикула нет — это нормально для проверки)"))
    except ApiError as e:
        record("wb_public", "Конкуренты WB", "card.wb.ru /cards/detail", "skipped", e.status or None,
               "WB недоступен — цены конкурентов собираться не будут: %s" % e.message)

    # ---- реклама ----
    perf = PerformanceClient(shop, opener=opener, save_raw=save_raw)
    if not perf.configured:
        record("performance", "Реклама", "/api/client/token", "not_configured", None,
               "ключи Performance API не заданы — реклама собираться не будет")
    else:
        try:
            perf._token()
            caps["ads"] = True
            record("performance", "Реклама", "/api/client/token", "ok", 200, "")
            camps = perf.get("/api/client/campaign")
            lst = camps.get("list") or []
            types = sorted({c.get("advObjectType") for c in lst if c.get("advObjectType")})
            caps["ads_cpc"] = "SKU" in types
            caps["ads_cpo"] = "SEARCH_PROMO" in types
            caps["ads_banner"] = bool({"BANNER", "VIDEO_BANNER"} & set(types))
            extra["ad_types"] = types
            record("performance", "Реклама", "/api/client/campaign", "ok", 200,
                   "кампаний: %d; типы: %s" % (len(lst), ", ".join(types) or "нет"))
            for method, verb, params in [
                ("/api/client/statistics/daily/json", "GET", {"dateFrom": _days(2), "dateTo": _days(1)}),
                ("/api/client/statistics/expense/json", "GET", {"dateFrom": _days(2), "dateTo": _days(1)}),
            ]:
                try:
                    perf.get(method, params)
                    record("performance", "Реклама", method, "ok", 200, "")
                except ApiError as e:
                    record("performance", "Реклама", method, _status_of(e), e.status or None, e.message)
            cpc = [c for c in lst if c.get("advObjectType") == "SKU"]
            bid_probes = []
            if cpc:
                bid_probes.append(("/api/client/campaign/{id}/v2/products", lambda: perf.get(
                    "/api/client/campaign/%s/v2/products" % cpc[0].get("id"), {"page": 1, "pageSize": 1})))
            if caps["ads_cpo"]:
                bid_probes.append(("/api/client/campaign/search_promo/v2/products", lambda: perf.post(
                    "/api/client/campaign/search_promo/v2/products", {"page": 1, "pageSize": 1})))
            for method, call in bid_probes:
                try:
                    call()
                    record("performance", "Реклама: ставки", method, "ok", 200, "")
                except ApiError as e:
                    record("performance", "Реклама: ставки", method, _status_of(e), e.status or None, e.message)
        except ApiError as e:
            record("performance", "Реклама", "/api/client/token", _status_of(e), e.status or None, e.message)

    if on_step:
        on_step(total, total, "готово")
    caps["checked_at"] = stamp
    caps.update({k: v for k, v in extra.items()})
    db.upsert("probe_results", results)
    shops.set_caps(code, caps)
    log.info("Проверка %s: %s", code, {k: v for k, v in caps.items() if isinstance(v, bool)})
    return {"shop": code, "caps": caps, "results": results}
