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


# две партии: первые карточки созданы 1 ноября, вторая партия — 20 ноября (22:30 UTC = 21 ноября по Москве)
CREATED = {101: "2026-11-01T10:00:00Z", 102: "2026-11-20T22:30:00Z", 103: "2026-11-01T12:00:00Z",
           104: "2026-11-20T22:40:00Z"}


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


class MockOzon:
    def __init__(self, premium_pro=True, reviews=False, ads=True, fail=None, seed=1):
        self.premium_pro = premium_pro
        self.reviews = reviews
        self.ads = ads
        self.fail = dict(fail or {})        # путь → HTTP-код ошибки
        self.calls = []
        self.rnd = random.Random(seed)
        self.reports = {}                   # UUID → (вид, параметры), для асинхронных отчётов рекламы

    def __call__(self, req, timeout):
        url = urllib.parse.urlparse(req.full_url)
        path = url.path
        body = json.loads(req.data.decode()) if req.data else {}
        self.calls.append(path)
        if path in self.fail:
            raise _err(req, self.fail[path], "mock failure")
        m = re.fullmatch(r"/api/client/statistics/([0-9a-f-]{36})", path)
        if m:
            return _Resp(200, json.dumps(self._report_state(m.group(1))).encode())
        if path == "/api/client/statistics/report":
            return self._report_file(urllib.parse.parse_qs(url.query)["UUID"][0])
        fn = getattr(self, "_" + path.strip("/").replace("/", "_").replace("-", "_"), None)
        if fn is None:
            return _Resp(200, b"{}")
        res = fn(body, urllib.parse.parse_qs(url.query), req)
        if isinstance(res, urllib.error.HTTPError):
            raise res
        return _Resp(200, json.dumps(res, ensure_ascii=False).encode())

    # ---- Seller API ----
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
                            "description_category_id": 17028922, "type_id": 91565, "created_at": CREATED[p],
                            "updated_at": "2026-12-01T10:00:00Z", "is_archived": False, "is_autoarchived": False,
                            "statuses": {"status_name": "Продается", "moderate_status": "approved"},
                            "visibility_details": {"has_price": True, "has_stock": True},
                            "model_info": {"model_id": 555, "count": 2}, "vat": "0.2", "volume_weight": 0.1,
                            "sources": [{"sku": s, "source": "SDS"}]})
        return {"items": out}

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
                          "marketing_seller_price": price * 0.95, "net_price": 0, "currency_code": "RUB",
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

    def _v1_product_rating_by_sku(self, b, q, r):
        return {"products": [{"sku": int(s), "rating": 87.5} for s in b.get("skus") or []]}

    def _v1_rating_summary(self, b, q, r):
        return {"premium": True, "premium_plus": False,
                "groups": [{"group_name": "Цены", "items": [{"rating": "rating_price", "name": "Индекс цен",
                                                             "current_value": 1.0, "status": "OK"}]}]}

    def _v2_review_count(self, b, q, r):
        if not self.reviews:
            return _err(r, 403, "Доступно для продавцов с подпиской Управление отзывами")
        return {"total": 10}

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

    def _postings(self, b, items, extra=None):
        out, n = [], 0
        for d in _days(b["filter"]["since"], b["filter"]["to"]):
            for sku, offer, name in items:
                rnd = random.Random("p%s%s" % (sku, d))
                for _ in range(rnd.randint(0, 2)):
                    n += 1
                    price = round(rnd.uniform(820, 940), 2)
                    old = round(price * 1.4, 2)
                    cancelled = rnd.random() < .1
                    pay = rnd.choice(["карта Ozon Банка", "картой онлайн", "карта Ozon Банка", "Система Быстрых Платежей",
                                      "автосписание с карты Ozon Банка при выдаче", "SberPay"])
                    out.append(dict({"posting_number": "%d-%04d-1" % (sku, n), "order_number": "%d-%04d" % (sku, n),
                                     "order_id": sku * 10000 + n,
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

    # FBO продаются карты и флешка; повербанк — только со своего склада (FBS), флешка ещё и rFBS
    def _v3_posting_fbo_list(self, b, q, r):
        return self._postings(b, [(s, o, n) for _, s, o, n in PRODUCTS if s != 9004])

    def _v4_posting_fbs_list(self, b, q, r):
        return self._postings(b, [(s, o, n) for _, s, o, n in PRODUCTS if s in (9003, 9004)],
                              lambda sku: {"tpl_integration_type": "ozon" if sku == 9004 else "non_integrated"})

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

    def _api_client_statistics_daily_json(self, b, q, r):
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
        return self._new_report("cpc", b)

    def _api_client_statistic_orders_generate_json(self, b, q, r):
        return self._new_report("cpo_selected", {"from": b["from"], "to": b["to"]})

    def _api_client_statistics_all_sku_promo_orders_generate_json(self, b, q, r):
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
                for _ in range(rnd.randint(0, 2)):
                    n += 1
                    price = round(rnd.uniform(820, 940), 2)
                    lines.append(";".join(str(x) for x in [
                        "%s.%s.%s" % (d[8:], d[5:7], d[:4]), "%s%04d" % (kind[-3:], n), "0%07d-0001-%d" % (sku, n),
                        sku, sku, offer, name, "Поиск", 1, ("%.2f" % price).replace(".", ","), "8,5",
                        ("%.2f" % (price * 0.085)).replace(".", ","), ("%.2f" % (price * 0.085)).replace(".", ",")]))
        lines.append("Всего;;;;;;;;;;;;")
        return _Resp(200, ("\ufeff" + "\n".join(lines)).encode("utf-8"), {"Content-Type": "text/csv"})
