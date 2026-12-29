"""Демо-Озон: правдоподобные ответы без обращения к настоящему API.

Используется в тестах и в демо-режиме (OZON_DATA_DEMO=1): можно посмотреть интерфейс и
проверить сбор, ничего не отправляя в магазин. Ответы по форме совпадают с документацией.
"""
import io
import json
import random
import re
import uuid
from datetime import date, timedelta
import urllib.error
import urllib.parse
from email.message import Message

PRODUCTS = [
    (101, 9001, "SD64-B1", "Карта памяти microSDXC 64 ГБ"),
    (102, 9002, "SD64-B2", "Карта памяти microSDXC 64 ГБ (партия 2)"),
    (103, 9003, "USB32-A", "Флешка USB 3.2 32 ГБ"),
    (104, 9004, "PB20K", "Повербанк 20000 мА·ч"),
]


# конкуренты на WB: nm_id → (название, бренд, продавец, цена ₽, цена до скидки ₽, остаток, рейтинг, отзывов)
WB_PRODUCTS = {
    100001: ("Карта памяти microSDXC 64 ГБ A1", "Kingston", "ООО Память", 799, 1490, 120, 4.8, 5321),
    100002: ("Карта памяти 64GB Class 10", "Netac", "ИП Иванов", 690, 1200, 35, 4.6, 812),
    100003: ("microSD 64 ГБ U3 V30", "SanDisk", "ООО Флеш", 915, 1800, 0, 4.9, 20110),
    100004: ("Флешка USB 3.2 32 ГБ металл", "Netac", "ИП Петров", 420, 900, 64, 4.7, 410),
    100005: ("Повербанк 20000 мА·ч 22,5 Вт", "Baseus", "ООО Заряд", 1990, 3500, 12, 4.8, 9876),
}


# две партии: первые карточки созданы 1 ноября, вторая партия — 20 ноября (22:30 UTC = 21 ноября по Москве)
TYPES = {9001: 91565, 9002: 91565, 9003: 970000002, 9004: 970000001}   # карта, карта, флешка, повербанк
CREATED = {101: "2026-11-01T10:00:00Z", 102: "2026-11-20T22:30:00Z", 103: "2026-11-01T12:00:00Z",
           104: "2026-11-20T22:40:00Z"}


def review(rid, sku, rating, published_at, status="PROCESSED", participant=True):
    return {"id": rid, "sku": sku, "rating": rating, "published_at": published_at, "status": status,
            "order_status": "DELIVERED", "is_rating_participant": participant}


def default_reviews():
    """Отзывы за последние три недели (от сегодняшнего дня): 9001 — шесть, 9003 — два, 9002 и 9004 — без отзывов."""
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).date()

    def at(days_ago, hhmm="10:00"):
        return "%sT%s:00Z" % ((today - timedelta(days=days_ago)).isoformat(), hhmm)
    return [review("r1", 9001, 5, at(20)), review("r2", 9001, 4, at(12)), review("r3", 9001, 5, at(12, "15:30")),
            review("r4", 9001, 3, at(6), "VIEWED"), review("r5", 9001, 1, at(3), "NEW", participant=False),
            review("r6", 9001, 5, at(2), "NEW"), review("r7", 9003, 5, at(9)), review("r8", 9003, 2, at(4))]


def question(qid, sku, published_at, status="NEW", answers=0):
    return {"id": qid, "sku": sku, "published_at": published_at, "status": status, "answers_count": answers}


def default_questions():
    """Вопросы за последние две недели: 9001 — три, 9003 — один."""
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).date()

    def at(days_ago, hhmm="11:00"):
        return "%sT%s:00Z" % ((today - timedelta(days=days_ago)).isoformat(), hhmm)
    return [question("q1", 9001, at(10), "PROCESSED", 1), question("q2", 9001, at(4), "VIEWED"),
            question("q3", 9001, at(4, "16:00")), question("q4", 9003, at(2))]


def _days(a, b):
    d, end = date.fromisoformat(a[:10]), date.fromisoformat(b[:10])
    while d <= end:
        yield d.isoformat()
        d += timedelta(days=1)


class _Resp:
    def __init__(self, status, body, headers=None):
        self.status = status
        self._b = body
        self.headers = headers or {}

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _err(req, code, msg):
    hdrs = Message()
    return urllib.error.HTTPError(req.full_url, code, msg, hdrs,
                                  io.BytesIO(json.dumps({"code": code, "message": msg}).encode()))


def supply_order(oid, state, created, cluster_id, wh_id, wh_name, slot_from=None, slot_to=None, updated=None,
                 supplies=1):
    """Заявка на поставку в формате /v3/supply-order/get. Таймслот — по местному времени склада (смещение +3 ч)."""
    return {"order_id": oid, "order_number": "%d" % (2000000000 + oid), "created_date": created, "state": state,
            "state_updated_date": updated or created,
            "dropoff_warehouse": {"warehouse_id": 1001, "name": "СЦ Отгрузки", "address": "Москва"},
            "timeslot": {"timeslot": {"from": slot_from, "to": slot_to},
                         "timezone_info": {"iana_name": "Europe/Moscow", "offset": "10800"}} if slot_from else None,
            "supplies": [{"supply_id": oid * 10 + k, "bundle_id": "b-%d-%d" % (oid, k), "state": state,
                          "macrolocal_cluster_id": cluster_id,
                          "storage_warehouse": {"warehouse_id": wh_id, "name": wh_name, "address": ""}}
                         for k in range(supplies)]}


def default_supplies():
    """Демо: одна заявка в пути (таймслот через 3 дня), одна принятая 20 дней назад."""
    t = date.today()
    iso = lambda d, h=10: "%sT%02d:00:00Z" % (d.isoformat(), h)  # noqa: E731
    orders = {
        1: supply_order(1, "IN_TRANSIT", iso(t - timedelta(days=4)), 154, 501, "ХОРУГВИНО_РФЦ",
                        iso(t + timedelta(days=3), 9), iso(t + timedelta(days=3), 10)),
        2: supply_order(2, "COMPLETED", iso(t - timedelta(days=30)), 154, 501, "ХОРУГВИНО_РФЦ",
                        iso(t - timedelta(days=22), 9), iso(t - timedelta(days=22), 10),
                        updated=iso(t - timedelta(days=20))),
    }
    bundles = {"b-1-0": [{"sku": 9001, "offer_id": "SD64-B1", "quantity": 40, "product_id": 101},
                         {"sku": 9003, "offer_id": "USB32-A", "quantity": 20, "product_id": 103}],
               "b-2-0": [{"sku": 9001, "offer_id": "SD64-B1", "quantity": 30, "product_id": 101}]}
    acts = {20: [{"act_id": 7, "type": "ACCEPTANCE", "items": [
        {"sku_info": {"sku": 9001, "offer_id": "SD64-B1"}, "declared_quantity": 30, "fact_quantity": 29,
         "approved_quantity": 29}]}]}
    return orders, bundles, acts


class MockOzon:
    def __init__(self, premium_pro=True, reviews=False, ads=True, fail=None, seed=1, questions=True):
        self.premium_pro = premium_pro
        self.ads_max_age_days = None  # реклама: старше — 400 (сколько хранит Озон, неизвестно)
        self.report_max_days = 31   # отчёт заказов: предел периода выдуман — проверяем, что сборщик дробит
        self.returns_max_days = 45   # возвраты: предел периода тоже выдуман — проверяем, что сборщик дробит
        self.rating_max_days = 20   # как у Озона: на длинный период — «too wide range» (точный предел неизвестен)
        self.reviews = reviews
        self.ads = ads
        self.fail = dict(fail or {})        # путь → HTTP-код ошибки
        self.calls = []
        self.bodies = []                    # (путь, тело запроса) — проверить, какие страницы спрашивали
        self.rnd = random.Random(seed)
        self.reports = {}                   # UUID → (вид, параметры), для асинхронных отчётов рекламы
        self.wb = {k: list(v) for k, v in WB_PRODUCTS.items()}   # тест может поменять цену или убрать карточку
        self.wb_format = "v4"               # v4 — {"products": [...]}, v2 — {"data": {"products": [...]}}
        self.review_items = default_reviews()
        self.questions = questions
        self.question_items = default_questions()
        self.supply_orders, self.supply_bundles, self.supply_acts = default_supplies()   # заявки на поставку FBO
        self.archived = {}                   # sku → (product_id, offer_id, name, created_at, type_id): товары в архиве
        self.rfbs_products = set()           # product_id, у которых остаток только на складе rFBS  # отзывы на свои товары (тест может заменить список)

    def __call__(self, req, timeout):
        url = urllib.parse.urlparse(req.full_url)
        path = url.path
        body = json.loads(req.data.decode()) if req.data else {}
        self.calls.append(path)
        self.bodies.append((path, body))
        if path in self.fail:
            raise _err(req, self.fail[path], "mock failure")
        if url.hostname == "www.ozon.ru" and path.startswith("/product/"):
            sku = path.strip("/").split("/")[-1]
            data = {"@type": "Product", "sku": sku, "name": "Demo",
                    "offers": {"price": "1250.50", "priceCurrency": "RUB"}}
            return _Resp(200, ('<script type="application/ld+json">' + json.dumps(data) + '</script>').encode())
        m = re.fullmatch(r"/api/client/statistics/([0-9a-f-]{36})", path)
        if m:
            return _Resp(200, json.dumps(self._report_state(m.group(1))).encode())
        if path.startswith("/reports/"):
            return self._report_csv(path.rsplit("/", 1)[1][:-4])
        m = re.fullmatch(r"/api/client/campaign/(\d+)/v2/products", path)
        if m:
            return _Resp(200, json.dumps(self.bids(m.group(1)), ensure_ascii=False).encode())
        if path == "/api/client/campaign/search_promo/v2/products":
            return _Resp(200, json.dumps(self._api_client_search_promo_v2_products(body, {}, req)).encode())
        if path == "/api/client/statistics/report":
            return self._report_file(urllib.parse.parse_qs(url.query)["UUID"][0])
        fn = getattr(self, "_" + path.strip("/").replace("/", "_").replace("-", "_"), None)
        if fn is None:
            return _Resp(200, b"{}")
        res = fn(body, urllib.parse.parse_qs(url.query), req)
        if isinstance(res, urllib.error.HTTPError):
            raise res
        return _Resp(200, json.dumps(res, ensure_ascii=False).encode())

    # ---- открытая карточка WB (card.wb.ru) ----
    def wb_product(self, nm):
        name, brand, seller, price, basic, qty, rating, fb = self.wb[nm]
        sizes = [{"name": "", "origName": "0", "optionId": nm * 10,
                  "stocks": [{"wh": 507, "dtype": 4, "qty": qty, "priority": 1}] if qty else [],
                  "price": {"basic": int(basic * 100), "product": int(price * 100), "total": int(price * 100),
                            "logistics": 0, "return": 0} if qty else None}]
        if not qty:
            sizes[0].pop("price")
        return {"id": nm, "root": nm // 10, "kindId": 0, "brand": brand, "brandId": 1, "name": name,
                "supplier": seller, "supplierId": 1000 + nm % 100, "supplierRating": 4.8, "pics": 5,
                "rating": round(rating), "reviewRating": rating, "nmReviewRating": rating,
                "feedbacks": fb, "nmFeedbacks": fb, "volume": 1, "colors": [], "sizes": sizes,
                "totalQuantity": qty}

    def _wb_detail(self, q):
        nms = [int(x) for x in (q.get("nm") or [""])[0].split(";") if x.strip().isdigit()]
        products = [self.wb_product(n) for n in nms if n in self.wb]
        return {"products": products} if self.wb_format == "v4" else {"state": 0, "data": {"products": products}}

    def _cards_v4_detail(self, b, q, r):
        if self.wb_format != "v4":
            return _err(r, 404, "not found")
        return self._wb_detail(q)

    def _cards_v2_detail(self, b, q, r):
        return self._wb_detail(q)

    # ---- Seller API ----
    # как у настоящего Озона: name — английский код, русское название — в description
    ACCRUAL_TYPES = [(1, "Acquiring", "Эквайринг"), (32, "Logistic", "Логистика"),
                     (29, "LastMileCourier", "Доставка до места выдачи"),
                     (46, "Placement", "Размещение товаров на складах Ozon"), (41, "PayPerClick", "Оплата за клик"),
                     (52, "Premium", "Подписка Premium")]

    def _v1_finance_accrual_types(self, b, q, r):
        return {"accrual_types": [{"id": i, "name": n, "description": d} for i, n, d in self.ACCRUAL_TYPES]}

    def accruals_of(self, day):
        """Начисления за день: продажи (иногда возврат), хранение по товару, реклама и подписка по магазину."""
        rub = lambda v: {"amount": "%.2f" % v, "currency": "RUB"}  # noqa: E731
        out, n = [], 0
        for _, sku, _, _ in PRODUCTS[:3]:
            rnd = random.Random("acc%s%s" % (sku, day))
            for k in range(rnd.randint(0, 2)):
                sign = -1 if rnd.random() < .1 else 1             # возврат — всё с обратным знаком
                price = round(rnd.uniform(700, 900), 2)           # цена продавца (до акций)
                paid = round(price * .6, 2)                        # заплатил покупатель
                bonus = round(price * .3, 2)                       # баллы за скидки — доплатил Озон
                sold = paid + bonus                                # реализовано
                com, last, logi = round(-sold * .19, 2), -35.0, -60.0
                inside = rnd.random() < .5                         # баллы внутри sale_amount или отдельно
                total = sold + com + last + logi
                n += 1
                out.append({"accrual_id": int(day.replace("-", "")) * 100 + n, "accrued_category": "POSTING",
                            "date": day, "unit_number": "%s-%s-%d" % (sku, day, k),
                            "posting": {"delivery_schema": "FBO", "products": [{
                                "sku": sku, "quantity": 1,
                                "commission": {"seller_price": rub(sign * price), "sale_price": rub(sign * paid),
                                               "sale_amount": rub(sign * (sold if inside else paid)),
                                               "commission": rub(sign * com), "sale_commission": rub(sign * com),
                                               "bonus": rub(sign * bonus), "coinvestment": rub(0), "commission_ratio": "0.19"},
                                "delivery": {"total_accrued": rub(sign * (last + logi)), "services": [
                                    {"type_id": 32, "accrued": rub(sign * logi)}, {"type_id": 29, "accrued": rub(sign * last)}]}}]},
                            "total_amount": rub(sign * total)})
            n += 1
            out.append({"accrual_id": int(day.replace("-", "")) * 100 + n, "accrued_category": "ITEM", "date": day,
                        "item_fees": {"fees": [{"sku": sku, "quantity": 5, "fees": [{"type_id": 46, "accrued": rub(-4.5)}]}]},
                        "total_amount": rub(-4.5)})
        for tid, amt in ((41, -150.0), (52, -33.0)):
            n += 1
            out.append({"accrual_id": int(day.replace("-", "")) * 100 + n, "accrued_category": "NON_ITEM", "date": day,
                        "unit_number": "ads-1", "non_item_fee": {"type_id": tid, "accrued": rub(amt)},
                        "total_amount": rub(amt)})
        return out

    def _v1_finance_accrual_by_day(self, b, q, r):
        day = b["date"]
        if day < "2022-01-01":
            return _err(r, 400, "date is too early")
        acc = self.accruals_of(day)
        start = int(b.get("last_id") or 0)
        page = acc[start:start + 5]
        return {"accruals": page, "last_id": str(start + 5) if start + 5 < len(acc) else ""}

    def _v1_roles(self, b, q, r):
        return {"expires_at": "2027-03-01T00:00:00Z", "roles": [{"name": "Admin read only", "methods": []}]}

    def _v1_seller_info(self, b, q, r):
        return {"company": {"name": "Demo"}}

    def _v3_product_list(self, b, q, r):
        items = [{"product_id": p, "offer_id": o, "sku": s, "archived": False} for p, s, o, _ in PRODUCTS]
        lim = int(b.get("limit") or 1000)
        return {"result": {"items": items[:lim], "last_id": "", "total_items": len(items)}}

    def _v3_product_info_list(self, b, q, r):
        ids = {int(x) for x in b.get("product_id") or []}
        skus = {int(x) for x in b.get("sku") or []}
        out = []
        for p, s, o, n in PRODUCTS:
            if (ids and p in ids) or (skus and s in skus) or (not ids and not skus):
                out.append({"id": p, "sku": s, "offer_id": o, "name": n, "barcodes": ["460%07d" % p],
                            "description_category_id": 17028922, "type_id": TYPES[s],
                            "created_at": CREATED[p],
                            "updated_at": "2026-12-01T10:00:00Z", "is_archived": False, "is_autoarchived": False,
                            "statuses": {"status_name": "Продается", "moderate_status": "approved"},
                            "visibility_details": {"has_price": True, "has_stock": True},
                            "model_info": {"model_id": 555, "count": 2}, "vat": "0.2", "volume_weight": 0.1,
                            "sources": [{"sku": s, "source": "SDS"}],
                            "stocks": {"has_stock": True, "stocks": [
                                {"sku": s, "source": "rfbs" if p in self.rfbs_products else "fbo",
                                 "present": 5, "reserved": 0}]}})
        for s, (p, o, n, created, tid) in self.archived.items():   # архивные — только по явному запросу sku
            if s in skus or p in ids:
                out.append({"id": p, "sku": s, "offer_id": o, "name": n, "barcodes": [], "type_id": tid,
                            "description_category_id": 17028922, "created_at": created,
                            "updated_at": "2026-09-01T10:00:00Z", "is_archived": True, "is_autoarchived": False,
                            "statuses": {"status_name": "В архиве"}, "visibility_details": {},
                            "sources": [{"sku": s, "source": "SDS"}], "stocks": {"stocks": []}})
        return {"items": out}

    NET_PRICE = {101: 280, 103: 150}   # себестоимость, указанная в ЛК (у остальных не указана)

    def _v5_product_info_prices(self, b, q, r):
        items = []
        for p, s, o, _ in PRODUCTS:
            price = 1000 + p
            items.append({
                "product_id": p, "offer_id": o, "acquiring": 15.5, "volume_weight": 0.1,
                "commissions": {"sales_percent_fbo": 12, "fbo_deliv_to_customer_amount": 25,
                                "fbo_direct_flow_trans_min_amount": 10, "fbo_direct_flow_trans_max_amount": 30,
                                "fbo_return_flow_amount": 50},
                "marketing_actions": {"actions": [{"title": "Скидка продавца", "value": 5,
                                                   "date_from": "2026-12-01T00:00:00Z",
                                                   "date_to": "2026-12-31T00:00:00Z"}],
                                      "ozon_actions_exist": True},
                "price": {"price": price, "old_price": price * 2, "min_price": price * 0.8,
                          "marketing_seller_price": price * 0.95, "net_price": self.NET_PRICE.get(p, 0), "currency_code": "RUB",
                          "auto_action_enabled": True, "auto_add_to_ozon_actions_list_enabled": False},
                "price_indexes": {
                    "color_index": "GREEN",
                    "ozon_index_data": {"min_price": price * 0.97, "min_price_in_seller": price * 0.97,
                                        "price_index_value": 1.03, "price_index_color": "YELLOW"},
                    "external_index_data": {"min_price": price * 1.1, "min_price_in_seller": price * 1.1,
                                            "price_index_value": 0.91, "price_index_color": "GREEN"},
                    "self_marketplaces_index_data": {}},
            })
        return {"items": items, "cursor": "", "total_items": len(items)}

    def _v1_product_prices_details(self, b, q, r):
        if not self.premium_pro:
            return _err(r, 403, "Доступно для продавцов с подпиской Premium Pro")
        out = []
        for p, s, o, _ in PRODUCTS:
            if str(s) in [str(x) for x in b.get("skus") or []]:
                price = 1000 + p
                out.append({"sku": s, "offer_id": o, "discount_percent": 18.5,
                            "customer_price": {"amount": str(round(price * 0.95 * 0.815, 2)), "currency": "RUB"},
                            "price": {"amount": str(price), "currency": "RUB"},
                            "price_indexes": [{"external_index_data": {"min_price": {"amount": "999", "currency": "RUB"},
                                                                       "price_index": 0.95, "url": "https://example.com/x"},
                                               "self_index_data": {}}],
                            "weight_index": [{"self_wb_index": 1.02,
                                              "self_wb_min_competitor_price": [{"amount": "990", "currency": "RUB"}]}]})
        return {"prices": out}

    def _v1_cluster_list(self, b, q, r):
        if b.get("cluster_type") not in ("CLUSTER_TYPE_OZON", "CLUSTER_TYPE_CIS"):
            return _err(r, 400, "cluster_type: invalid value")
        if b["cluster_type"] == "CLUSTER_TYPE_CIS":
            return {"clusters": []}
        return {"clusters": [{"id": 154, "macrolocal_cluster_id": 4039, "name": "Москва, МО и Дальние регионы",
                              "type": "CLUSTER_TYPE_OZON",
                              "logistic_clusters": [{"warehouses": [{"warehouse_id": 501, "name": "ХОРУГВИНО_РФЦ",
                                                                     "type": "FULL_FILLMENT"}]}]}]}

    def _v1_warehouse_ozon_list(self, b, q, r):
        if not b.get("warehouse_types"):
            return _err(r, 400, "invalid WarehouseOZONListRequest.WarehouseTypes: value must contain at least 1 item(s)")
        return {"warehouses": [{"warehouse_id": 1020, "name": "ХОРУГВИНО_РФЦ", "warehouse_type": "FULL_FILLMENT"}]}

    def _v1_report_finance_realization_list(self, b, q, r):
        from datetime import date
        d = (date.fromisoformat(b["to"]) - date.fromisoformat(b["from"])).days
        if d > 31:
            return _err(r, 400, "max interval between dates 'from' and 'to' is no more than 31 days")
        return {"reports": []}

    def _v1_description_category_tree(self, b, q, r):
        return {"result": [{"description_category_id": 1000, "category_name": "Электроника", "disabled": True,
                            "children": [
                                {"description_category_id": 17028922, "category_name": "Карты памяти и флешки",
                                 "disabled": False, "children": [
                                     {"type_id": 91565, "type_name": "Карта памяти", "disabled": False, "children": []}]},
                                {"description_category_id": 17028922, "category_name": "Карты памяти и флешки",
                                 "disabled": False, "children": [
                                     {"type_id": 970000002, "type_name": "Флеш-накопитель", "children": []}]},
                                {"description_category_id": 17028922, "category_name": "Карты памяти и флешки",
                                 "children": [{"type_id": 970000001, "type_name": "Внешний аккумулятор"}]}]}]}

    def _v1_product_rating_by_sku(self, b, q, r):
        return {"products": [{"sku": int(s), "rating": 87.5} for s in b.get("skus") or []]}

    def _v1_rating_summary(self, b, q, r):
        return {"premium": True, "premium_plus": False, "penalty_score_exceeded": False,
                "localization_index": {"calculation_date": "2026-12-04", "localization_percentage": 71},
                "groups": [
                    {"group_name": "Цены", "items": [
                        {"rating": "rating_price_green", "name": "Выгодный индекс цен", "current_value": 0.62,
                         "past_value": 0.58, "status": "OK", "value_type": "PERCENT",
                         "change": {"direction": "DIRECTION_RISE", "meaning": "MEANING_GOOD"}}]},
                    {"group_name": "Товары", "items": [
                        {"rating": "rating_review_avg_score_total", "name": "Средняя оценка товаров",
                         "current_value": 4.8, "past_value": 4.8, "status": "OK", "value_type": "RATING"}]},
                    {"group_name": "Логистика", "items": [
                        {"rating": "rating_on_time", "name": "Заказы вовремя", "current_value": 98.5,
                         "status": "OK", "value_type": "PERCENT"}]}]}

    def _v1_rating_history(self, b, q, r):
        if len(list(_days(b["date_from"], b["date_to"]))) > self.rating_max_days:
            return _err(r, 400, "too wide range")
        out = []
        for name in b.get("ratings") or []:
            rnd = random.Random("r" + name)
            vals = [{"date_from": d + "T00:00:00Z", "date_to": d + "T00:00:00Z",
                     "value": round(rnd.uniform(4.6, 4.9) if "review" in name else rnd.uniform(0.5, 0.7)
                                    if "price" in name else rnd.uniform(90, 100), 2),
                     "status": {"danger": False, "premium": True, "warning": False}}
                    for d in _days(b["date_from"], b["date_to"])]
            out.append({"rating": name, "danger_threshold": 80, "warning_threshold": 90, "premium_threshold": 95,
                        "values": vals})
        return {"ratings": out, "premium_scores": []}

    CLUSTERS = [(1, "Москва, МО и Дальние регионы", 1020, "ХОРУГВИНО_РФЦ"), (2, "Санкт-Петербург и СЗО", 1030, "СПБ_БУГРЫ_РФЦ"),
                (3, "Казань", 1040, "КАЗАНЬ_РФЦ")]

    def _v1_analytics_stocks(self, b, q, r):
        items = []
        rfbs_skus = {s for p, s, _, _ in PRODUCTS if p in self.rfbs_products}
        for s in b.get("skus") or []:
            if int(s) in rfbs_skus:          # товар только со своего склада — на складах Озона его нет
                continue
            for cid, cname, wid, wname in self.CLUSTERS:
                rnd = random.Random("s%s%s" % (s, cid))
                items.append({"sku": int(s), "offer_id": "x", "cluster_id": cid, "cluster_name": cname,
                              "warehouse_id": wid, "warehouse_name": wname,
                              "available_stock_count": rnd.randint(0, 60), "transit_stock_count": rnd.randint(0, 20),
                              "ads": 3.2, "ads_cluster": round(rnd.uniform(0.2, 2), 2), "idc": 21.5,
                              "idc_cluster": round(rnd.uniform(5, 40), 1), "turnover_grade": "GOOD"})
        return {"items": items}

    def _v1_analytics_local_sale_items_clusters_info(self, b, q, r):
        f = b["filter"]
        items = []
        for s in f.get("skus") or []:
            for cid, *_ in self.CLUSTERS[:2]:
                rnd = random.Random("l%s%s%s" % (s, cid, f["period"]["from"]))
                tot = rnd.randint(1, 10)
                loc = rnd.randint(0, tot)
                items.append({"sku": int(s), "macrolocal_cluster_to_id": cid,
                              "metrics": {"local_data": {"index": round(loc / tot * 100, 1), "local_quantity": loc,
                                                         "total_quantity": tot},
                                          "overpayment": {"total": (tot - loc) * 25.0, "non_local_delivery": 25.0},
                                          "impact_share": 10.0, "recommended_supply": 5}})
        off = int(b.get("offset") or 0)
        return {"items": items[off:off + int(b.get("limit") or 1000)], "total": len(items)}

    def _v1_actions(self, b, q, r):
        return {"result": [
            {"id": 501, "title": "Распродажа декабря", "action_type": "DISCOUNT", "date_start": "2026-12-01T00:00:00Z",
             "date_end": "2026-12-31T23:59:59Z", "is_participating": True, "participating_products_count": 2,
             "potential_products_count": 4, "discount_type": "PERCENT", "discount_value": 15},
            {"id": 502, "title": "Новогодний буст", "action_type": "STOCK_DISCOUNT", "date_start": "2026-12-10T00:00:00Z",
             "date_end": "2026-12-25T23:59:59Z", "is_participating": False, "participating_products_count": 0,
             "potential_products_count": 3},
            # тип эластичного бустинга в документации не перечислен — в демо он назван условно
            {"id": 503, "title": "Эластичный бустинг", "action_type": "ELASTIC_BOOST", "date_start": "2026-12-01T00:00:00Z",
             "date_end": "2027-01-31T23:59:59Z", "is_participating": True, "participating_products_count": 1,
             "potential_products_count": 4}]}

    def _v2_actions_products(self, b, q, r):
        if not 0 < int(b.get("limit") or 0) <= 100:
            return _err(r, 400, "Request validation error: invalid ActionsProductsRequest.Limit: value must be inside range (0, 100]")
        if b.get("action_id") == 503:
            return {"products": [{"id": 103, "action_price": {"amount": "780.00"}, "price": {"amount": "1000.00"},
                                  "max_action_price": {"amount": "900.00"}, "current_boost": 12, "min_boost": 5,
                                  "max_boost": 15, "price_min_elastic": {"amount": "700", "currency": "RUB"},
                                  "price_max_elastic": {"amount": "900", "currency": "RUB"}, "add_mode": "SELLER"}],
                    "total": 1, "last_id": ""}
        if b.get("action_id") != 501:
            return {"products": [], "total": 0}
        return {"products": [{"id": p, "action_price": {"amount": "799.00"}, "price": {"amount": "1000.00"},
                              "max_action_price": {"amount": "820.00"}, "current_boost": 5, "add_mode": "MANUAL"}
                             for p in (101, 103)], "total": 2, "last_id": ""}

    # ---- стратегии ценообразования: 101 — в своей стратегии, 103 — в выключенной системной ----
    STRATEGIES = [{"id": "st-1", "name": "Ниже конкурентов", "type": "COMP_PRICE", "enabled": True,
                   "products_count": 1, "competitors_count": 2, "updated_at": "2026-11-25T10:00:00Z"},
                  {"id": "st-2", "name": "Системная", "type": "MIN_EXT_PRICE", "enabled": False,
                   "products_count": 1, "competitors_count": 0, "updated_at": "2026-11-20T10:00:00Z"}]
    STRATEGY_PRODUCTS = {"st-1": ["101"], "st-2": ["103"]}

    def _v1_pricing_strategy_list(self, b, q, r):
        # документация пишет «от 1 до 50», но Озон 10.12.2026 на 50 ответил 400 — граница не включается
        if not 0 < int(b.get("limit") or 0) < 50:
            return _err(r, 400, "invalid Limit: value must be inside range (0, 50)")
        page, lim = int(b.get("page") or 1), int(b["limit"])
        return {"strategies": self.STRATEGIES[(page - 1) * lim:page * lim], "total": len(self.STRATEGIES)}

    def _v1_pricing_strategy_products_list(self, b, q, r):
        return {"result": {"product_id": self.STRATEGY_PRODUCTS.get(b.get("strategy_id"), [])}}

    # ---- заявки на поставку FBO (только чтение) ----
    SUPPLY_STATES = ("DATA_FILLING", "READY_TO_SUPPLY", "ACCEPTED_AT_SUPPLY_WAREHOUSE", "IN_TRANSIT",
                     "ACCEPTANCE_AT_STORAGE_WAREHOUSE", "REPORTS_CONFIRMATION_AWAITING", "REPORT_REJECTED", "COMPLETED",
                     "REJECTED_AT_SUPPLY_WAREHOUSE", "CANCELLED", "OVERDUE")

    def _v3_supply_order_list(self, b, q, r):
        f = b.get("filter") or {}
        if not f.get("states") or set(f["states"]) - set(self.SUPPLY_STATES):
            return _err(r, 400, "filter.states: invalid value")
        lim = int(b.get("limit") or 0)
        if not 1 <= lim <= 100 or b.get("sort_by") not in ("ORDER_CREATION", "ORDER_STATE_UPDATED_AT",
                                                          "TIMESLOT_FROM_UTC", "TIMESLOT_FROM_LOCAL"):
            return _err(r, 400, "limit must be 1..100, sort_by required")
        ids = sorted((o["order_id"] for o in self.supply_orders.values() if o["state"] in f["states"]), reverse=True)
        last = int(b.get("last_id") or 0)
        if last:
            ids = [i for i in ids if i < last]
        page = ids[:lim]
        return {"order_ids": [str(i) for i in page], "last_id": str(page[-1]) if len(ids) > lim else ""}

    def _v3_supply_order_get(self, b, q, r):
        ids = [int(x) for x in b.get("order_ids") or []]
        if not 1 <= len(ids) <= 50:
            return _err(r, 400, "order_ids: 1..50")
        return {"orders": [self.supply_orders[i] for i in ids if i in self.supply_orders]}

    def _v1_supply_order_bundle(self, b, q, r):
        ids = b.get("bundle_ids") or []
        lim = int(b.get("limit") or 0)
        if not ids or not 1 <= lim <= 100:
            return _err(r, 400, "bundle_ids and limit 1..100 required")
        items = [it for i in ids for it in self.supply_bundles.get(i, [])]
        start = int(b.get("last_id") or 0)
        page = items[start:start + lim]
        more = start + lim < len(items)
        return {"items": page, "total_count": len(items), "has_next": more, "last_id": str(start + lim) if more else ""}

    def _v1_supply_order_act_product_get(self, b, q, r):
        sid = int(b.get("supply_id") or 0)
        return {"supply_id": sid, "supply_acts": self.supply_acts.get(sid, []), "skus_defects": []}

    # ---- вопросы покупателей (Premium Plus) ----
    def _v1_question_list(self, b, q, r):
        if not self.questions:
            return _err(r, 403, "Доступно для продавцов с подпиской Premium Plus")
        lim = int(b.get("limit") or 0)
        if not 1 <= lim <= 100:
            return _err(r, 400, "limit must be between 1 and 100")
        f = b.get("filter") or {}
        items = sorted(self.question_items, key=lambda x: (x["published_at"], x["id"]))
        if f.get("date_from"):
            items = [x for x in items if x["published_at"] >= f["date_from"]]
        if f.get("date_to"):
            items = [x for x in items if x["published_at"] < f["date_to"]]
        if b.get("last_id"):
            ids = [x["id"] for x in items]
            items = items[ids.index(b["last_id"]) + 1:] if b["last_id"] in ids else []
        page = items[:lim]
        return {"questions": [dict(x, text="Текст вопроса", author_name="Покупатель", answers_count=x.get("answers_count", 0))
                              for x in page],
                "has_next": len(items) > lim, "last_id": page[-1]["id"] if page else ""}

    def _v2_review_count(self, b, q, r):
        if not self.reviews:
            return _err(r, 403, "Доступно для продавцов с подпиской Управление отзывами")
        return {"total": len(self.review_items)}

    def _v2_review_list(self, b, q, r):
        if not self.reviews:
            return _err(r, 403, "Доступно для продавцов с подпиской Управление отзывами или Premium Pro")
        lim = b.get("limit")
        if not isinstance(lim, int) or not 20 <= lim <= 100:
            return _err(r, 400, "limit must be between 20 and 100")
        f = b.get("filters") or {}
        items = sorted(self.review_items, key=lambda x: (x["published_at"], x["id"]))
        if f.get("published_from"):
            items = [x for x in items if x["published_at"] >= f["published_from"]]
        if f.get("published_to"):
            items = [x for x in items if x["published_at"] < f["published_to"]]
        if f.get("skus"):
            items = [x for x in items if str(x["sku"]) in {str(s) for s in f["skus"]}]
        if f.get("status") not in (None, "ALL"):
            items = [x for x in items if x["status"] == f["status"]]
        if b.get("sort_dir") == "DESC":
            items.reverse()
        if b.get("last_id"):
            ids = [x["id"] for x in items]
            items = items[ids.index(b["last_id"]) + 1:] if b["last_id"] in ids else []
        page = items[:lim]
        return {"reviews": [dict(x, text="Текст отзыва", comments_amount=0, photos_amount=0, videos_amount=0)
                            for x in page],
                "has_next": len(items) > lim, "last_id": page[-1]["id"] if page else ""}

    def _v1_analytics_data(self, b, q, r):
        metrics = b.get("metrics") or []
        if not self.premium_pro and any(m not in ("revenue", "ordered_units") for m in metrics):
            return _err(r, 403, "metric is not available")
        rows = []
        for d in _days(b["date_from"], b["date_to"]):
            for _, sku, _, name in PRODUCTS:
                rnd = random.Random("a%s%s" % (sku, d))
                units = rnd.randint(2, 14)
                vals = {"revenue": round(units * rnd.uniform(800, 950), 2), "ordered_units": units,
                        "hits_view": units * rnd.randint(150, 260), "hits_tocart": units * rnd.randint(3, 6),
                        "session_view": units * rnd.randint(90, 150), "conv_tocart": round(rnd.uniform(2, 6), 2),
                        "position_category": round(rnd.uniform(5, 60), 1)}
                rows.append({"dimensions": [{"id": str(sku), "name": name}, {"id": d, "name": ""}],
                             "metrics": [vals.get(m, rnd.randint(0, 50)) for m in metrics]})
        off, lim = int(b.get("offset") or 0), int(b.get("limit") or 1000)
        return {"result": {"data": rows[off:off + lim], "totals": []}}

    def _postings(self, b, items, extra=None, base=0):
        out, n = [], 0
        for d in _days(b["filter"]["since"], b["filter"]["to"]):
            for sku, offer, name in items:
                rnd = random.Random("p%s%s" % (sku, d))
                for k in range(rnd.randint(0, 2)):
                    n = int(d.replace("-", "")[2:]) * 10 + k + base    # номер не зависит от периода запроса
                    price = round(rnd.uniform(820, 940), 2)
                    old = round(price * 1.4, 2)
                    cancelled = rnd.random() < .1
                    pay = rnd.choice(["карта Ozon Банка", "картой онлайн", "карта Ozon Банка", "Система Быстрых Платежей",
                                      "автосписание с карты Ozon Банка при выдаче", "SberPay"])
                    out.append(dict({"posting_number": "%d-%d-1" % (sku, n), "order_number": "%d-%d" % (sku, n),
                                     "order_id": sku * 10 ** 8 + n,
                                     "created_at": d + "T09:00:00Z", "in_process_at": d + "T09:00:00Z",
                                     "status": "cancelled" if cancelled else "delivered",
                                     "cancellation": {"cancel_reason": "Покупатель передумал", "cancellation_initiator": "Клиент",
                                                      "cancellation_type": "client"} if cancelled else {},
                                     "products": [{"sku": sku, "offer_id": offer, "name": name, "quantity": 1,
                                                   "price": {"amount": "%.2f" % price, "currency": "RUB"}}],
                                     "analytics_data": {"city": rnd.choice(["Москва", "Санкт-Петербург", "Казань", "Екатеринбург"]),
                                                        "delivery_type": rnd.choice(["PVZ", "Courier"]),
                                                        "is_premium": rnd.random() < .3, "is_legal": rnd.random() < .05,
                                                        "payment_type_group_name": pay, "warehouse_id": 1020,
                                                        "warehouse_name": "ХОРУГВИНО_РФЦ"},
                                     "financial_data": {"cluster_from": "Москва, МО и Дальние регионы", "cluster_to": "Москва",
                                                        "products": [{"product_id": sku, "price": price, "old_price": old,
                                                                      "total_discount_value": round(old - price, 2),
                                                                      "total_discount_percent": round((old - price) / old * 100, 2),
                                                                      "commission": {"amount": round(price * .19, 2), "percent": 19, "currency": "RUB"},
                                                                      "payout": round(price * .81, 2), "actions": ["Скидка 30%"]}]}},
                                    **(extra(sku) if extra else {})))
        return {"postings": out, "cursor": "", "has_next": False}

    # ---- отчёт «Заказы со склада Ozon»: «Оплачено покупателем» = 86 % цены продавца ----
    def _v1_report_postings_create(self, b, q, r):
        f = b.get("filter") or {}
        if f.get("delivery_schema") != ["fbo"]:
            return _err(r, 400, "delivery_schema: only one value")
        if len(list(_days(f["processed_at_from"], f["processed_at_to"]))) > self.report_max_days:
            return _err(r, 400, "period is too long")
        u = "rep-%d" % len(self.reports)
        self.reports[u] = ["postings", f, 0]
        return {"result": {"code": u}}

    def _v1_report_info(self, b, q, r):
        rep = self.reports[b["code"]]
        rep[2] += 1
        done = rep[2] > 1
        return {"result": {"code": b["code"], "status": "success" if done else "processing",
                           "file": "https://cdn.example/reports/%s.csv" % b["code"] if done else ""}}

    def _v1_report_list(self, b, q, r):
        return {"result": {"reports": [], "total": 0}}

    def _report_csv(self, code):
        f = self.reports[code][1]
        posts = self._v3_posting_fbo_list({"filter": {"since": f["processed_at_from"], "to": f["processed_at_to"]}},
                                          {}, None)["postings"]
        head = ["Номер заказа", "Номер отправления", "Принят в обработку", "Дата отгрузки", "Статус", "Дата доставки",
                "Фактическая дата передачи в доставку", "Сумма для расчета тарифа", "Название товара", "SKU", "Артикул",
                "Оплачено покупателем", "Код валюты покупателя", "Количество", "Кластер отгрузки", "Кластер доставки",
                "Склад отгрузки", "Способ доставки", "Сегмент клиента", "Юридическое лицо", "Способ оплаты"]
        lines = [";".join('"%s"' % h for h in head)]
        for p in posts:
            it, fin = p["products"][0], p["financial_data"]["products"][0]
            t = p["created_at"][:10] + " 12:00:00"
            lines.append(";".join('"%s"' % v for v in [
                p["order_number"], p["posting_number"], t, "", "Доставлен" if p["status"] == "delivered" else "Отменён",
                "", "", "%.2f" % fin["old_price"], it["name"], it["sku"], it["offer_id"],
                "%.2f" % (fin["price"] * .86 * it["quantity"]), "RUB", it["quantity"], "Москва, МО и Дальние регионы",
                p["financial_data"]["cluster_to"], "ХОРУГВИНО_РФЦ", "ПВЗ", "Не премиум", "нет", "Ozon Банк"]))
        return _Resp(200, ("\ufeff" + "\n".join(lines)).encode("utf-8"), {"Content-Type": "text/csv"})

    # FBO продаются карты и флешка; повербанк — только со своего склада (FBS), флешка ещё и rFBS
    def _v3_posting_fbo_list(self, b, q, r):
        return self._postings(b, [(s, o, n) for _, s, o, n in PRODUCTS if s != 9004])

    def _v4_posting_fbs_list(self, b, q, r):
        return self._postings(b, [(s, o, n) for _, s, o, n in PRODUCTS if s in (9003, 9004)],
                              lambda sku: {"tpl_integration_type": "ozon" if sku == 9004 else "non_integrated"}, base=5)

    def _v1_returns_list(self, b, q, r):
        """Возвраты по отправлениям FBO: статус меняется через 7 дней после заказа; ~15 % доставленных
        возвращают, по отменённым приходит запись «Cancellation» (её витрина не должна вычесть второй раз)."""
        f = (b.get("filter") or {}).get("visual_status_change_moment") or {}
        if not f:
            return {"returns": [], "has_next": False}
        t0, t1 = f["time_from"][:10], f["time_to"][:10]
        if len(list(_days(t0, t1))) > self.returns_max_days:
            return _err(r, 400, "period is too long: max 45 days")
        shift = lambda d, k: (date.fromisoformat(d) + timedelta(days=k)).isoformat()
        posts = self._v3_posting_fbo_list({"filter": {"since": shift(t0, -7) + "T00:00:00Z",
                                                      "to": shift(t1, -8) + "T23:59:59Z"}}, q, r)["postings"]
        out = []
        for p in posts:
            rnd = random.Random("r" + p["posting_number"])
            cancelled = p["status"] == "cancelled"
            if not cancelled and rnd.random() >= .15:
                continue
            it, fin = p["products"][0], p["financial_data"]["products"][0]
            rid = int(p["order_id"])
            out.append({"id": rid, "schema": "FBO", "type": "Cancellation" if cancelled else "ClientReturn",
                        "posting_number": p["posting_number"], "order_number": p["order_number"],
                        "order_id": p["order_id"], "return_reason_name": "Не подошёл размер",
                        "product": {"sku": it["sku"], "offer_id": it["offer_id"], "name": it["name"],
                                    "quantity": it["quantity"], "price": {"price": fin["price"], "currency_code": "RUB"}},
                        "logistic": {"return_date": shift(p["created_at"][:10], 7) + "T10:00:00Z"},
                        "visual": {"status": {"id": 1, "display_name": "Возвращён на склад", "sys_name": "ReturnedToOzon"},
                                   "change_moment": shift(p["created_at"][:10], 7) + "T10:00:00Z"}})
        last = int(b.get("last_id") or 0)
        out = sorted((x for x in out if x["id"] > last), key=lambda x: x["id"])
        lim = int(b.get("limit") or 500)
        return {"returns": out[:lim], "has_next": len(out) > lim}

    def _v1_analytics_decommissioned_goods(self, b, q, r):
        """Списанные товары: каждые 10 дней одна штука со склада."""
        f, size, page = b["filter"], b["page_size"], b["page"]
        if page < 1:
            return _err(r, 400, "page must be greater than 0")
        out = [{"date": d + "T09:00:00Z", "sku": PRODUCTS[0][1], "quantity": 1, "delivery_schema": "FBO",
                "dispose_reason": "AUTODISPOSAL_STOCK", "disposal_fee": 25, "compensation_type": "NO_COMPENSATION",
                "compensation_price": 0} for d in _days(f["date_from"][:10], f["date_to"][:10]) if d.endswith("0")]
        return {"items": out[(page - 1) * size:page * size], "total_count": len(out)}

    # ---- Performance API ----
    def _api_client_token(self, b, q, r):
        if not self.ads:
            return _err(r, 401, "invalid client")
        return {"access_token": "demo-token", "expires_in": 1800, "token_type": "Bearer"}

    CAMPAIGNS = [{"id": "1101", "title": "Демо CPC", "advObjectType": "SKU", "paymentType": "CPC",
                  "state": "CAMPAIGN_STATE_RUNNING", "dailyBudget": "1500000000", "placement": "PLACEMENT_SEARCH_AND_CATEGORY"},
                 {"id": "1102", "title": "Оплата за заказ", "advObjectType": "SEARCH_PROMO", "paymentType": "CPO",
                  "state": "CAMPAIGN_STATE_RUNNING"},
                 {"id": "1103", "title": "Баннер", "advObjectType": "BANNER", "paymentType": "CPM",
                  "state": "CAMPAIGN_STATE_INACTIVE"}]

    def bids(self, cid):
        """Ставки CPC: меняются через бид-сдвиг self.bid_shift (для теста событий)."""
        sh = getattr(self, "bid_shift", 0)
        return {"products": [{"sku": str(s), "bid": str(12000000 + s % 7 * 1000000 + sh), "title": n}
                             for _, s, _, n in PRODUCTS[:3]]}

    def _api_client_search_promo_v2_products(self, b, q, r):
        return {"products": [{"sku": str(s), "bid": 8.5, "bidPrice": "75.00", "searchPromoStatus": True,
                              "visibilityIndex": "5", "previousBid": {"bid": 7.0, "updatedAt": "2026-12-01T10:00:00Z"}}
                             for _, s, _, _ in PRODUCTS[:2]], "total": "2"}

    def _api_client_campaign(self, b, q, r):
        return {"list": self.CAMPAIGNS, "total": str(len(self.CAMPAIGNS))}

    @staticmethod
    def _cpc(sku, d):
        rnd = random.Random("c%s%s" % (sku, d))
        views = rnd.randint(800, 3000)
        clicks = int(views * rnd.uniform(0.02, 0.05))
        orders = rnd.randint(0, 4)
        return {"views": views, "clicks": clicks, "toCart": orders + rnd.randint(0, 3),
                "expense": round(clicks * rnd.uniform(9, 16), 2), "orders": orders,
                "sales": round(orders * rnd.uniform(820, 940), 2)}

    def _too_old(self, d_from):
        if self.ads_max_age_days is None:
            return False
        from . import config
        return d_from[:10] < (config.now_msk().date() - timedelta(days=self.ads_max_age_days)).isoformat()

    def _api_client_statistics_daily_json(self, b, q, r):
        if self._too_old(q["dateFrom"][0]):
            return _err(r, 400, "dateFrom is too old")
        rows = []
        for d in _days(q["dateFrom"][0], q["dateTo"][0]):
            exp = sum(self._cpc(s, d)["expense"] for _, s, _, _ in PRODUCTS)
            rows.append({"id": "1101", "title": "Демо CPC", "date": d, "views": "10000", "clicks": "300",
                         "moneySpent": ("%.2f" % exp).replace(".", ","), "avgBid": "12,00", "orders": "5",
                         "ordersMoney": "4500,00"})
            rows.append({"id": "1102", "title": "Оплата за заказ", "date": d, "views": "0", "clicks": "0",
                         "moneySpent": "300,00", "orders": "2", "ordersMoney": "1800,00"})
        return {"rows": rows}

    def _api_client_statistics_expense_json(self, b, q, r):
        return {"rows": [{"id": "1101", "date": d, "title": "Демо CPC", "moneySpent": "500,00",
                          "bonusSpent": "50,00", "prepaymentSpent": "450,00"}
                         for d in _days(q["dateFrom"][0], q["dateTo"][0])]}

    def _api_client_statistics_products_sku(self, b, q, r):
        rows = []
        for d in _days(b["dateFrom"], b["dateTo"]):
            for _, sku, _, name in PRODUCTS:
                c = self._cpc(sku, d)
                rows.append({"campaignId": "1101", "sku": str(sku), "date": d, "views": str(c["views"]),
                             "clicks": str(c["clicks"]), "toCart": str(c["toCart"]), "expense": str(c["expense"]),
                             "orders": str(c["orders"]), "sales": str(c["sales"]),
                             "drr": round(c["expense"] / c["sales"] * 100, 2) if c["sales"] else 0})
        return {"rows": rows}

    def _new_report(self, kind, params):
        u = str(uuid.UUID(int=self.rnd.getrandbits(128)))
        self.reports[u] = [kind, params, 0]
        return {"UUID": u}

    def _api_client_statistics_json(self, b, q, r):
        if self._too_old(b["dateFrom"]):
            return _err(r, 400, "dateFrom is too old")
        return self._new_report("cpc", b)

    def _api_client_statistic_orders_generate_json(self, b, q, r):
        if self._too_old(b["from"]):
            return _err(r, 400, "from is too old")
        return self._new_report("cpo_selected", {"from": b["from"], "to": b["to"]})

    def _api_client_statistics_all_sku_promo_orders_generate_json(self, b, q, r):
        if self._too_old(q["timeBounds.from"][0]):
            return _err(r, 400, "from is too old")
        return self._new_report("cpo_all", {"from": q["timeBounds.from"][0], "to": q["timeBounds.to"][0]})

    def _report_state(self, u):
        rep = self.reports[u]
        rep[2] += 1
        return {"UUID": u, "state": "OK" if rep[2] > 1 else "IN_PROGRESS", "link": "/api/client/statistics/report?UUID=" + u}

    def _report_file(self, u):
        kind, p, _ = self.reports[u]
        if kind == "cpc":   # JSON: {id кампании: {report: {rows}}}, числа — как в отчётах Озона, «1 234,56»
            out = {}
            for cid in p["campaigns"]:
                rows = []
                for d in _days(p["dateFrom"], p["dateTo"]):
                    for _, sku, _, name in PRODUCTS:
                        c = self._cpc(sku, d)
                        rows.append({"date": "%s.%s.%s" % (d[8:], d[5:7], d[:4]), "sku": str(sku), "title": name,
                                     "views": "{:,}".format(c["views"]).replace(",", " "), "clicks": str(c["clicks"]),
                                     "toCart": str(c["toCart"]), "moneySpent": ("%.2f" % c["expense"]).replace(".", ","),
                                     "orders": str(c["orders"]), "ordersMoney": ("%.2f" % c["sales"]).replace(".", ","),
                                     "avgBid": "11,50"})
                out[cid] = {"title": "Демо CPC", "report": {"rows": rows, "totals": {"views": "1"}}}
            return _Resp(200, json.dumps(out, ensure_ascii=False).encode())
        # оплата за заказ — CSV с русскими заголовками, как в выгрузке из кабинета
        lines = ["Отчёт по заказам;;;", "Дата;ID заказа;Номер заказа;SKU;SKU продвигаемого товара;Артикул;"
                 "Наименование;Источник заказа;Количество;Стоимость, ₽;Ставка, %;Ставка, ₽;Расход, ₽"]
        n = 0
        for d in _days(p["from"][:10], p["to"][:10]):
            for _, sku, offer, name in PRODUCTS[:2] if kind == "cpo_selected" else PRODUCTS[2:]:
                rnd = random.Random("o%s%s%s" % (kind, sku, d))
                for k in range(rnd.randint(0, 2)):
                    n = int("%s%d%d" % (d.replace("-", "")[2:], sku % 1000, k))   # не зависит от периода отчёта
                    price = round(rnd.uniform(820, 940), 2)
                    lines.append(";".join(str(x) for x in [
                        "%s.%s.%s" % (d[8:], d[5:7], d[:4]), "%s%04d" % (kind[-3:], n), "0%07d-0001-%d" % (sku, n),
                        sku, sku, offer, name, "Поиск", 1, ("%.2f" % price).replace(".", ","), "8,5",
                        ("%.2f" % (price * 0.085)).replace(".", ","), ("%.2f" % (price * 0.085)).replace(".", ",")]))
        lines.append("Всего;;;;;;;;;;;;")
        return _Resp(200, ("\ufeff" + "\n".join(lines)).encode("utf-8"), {"Content-Type": "text/csv"})
