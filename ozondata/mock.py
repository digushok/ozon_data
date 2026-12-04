"""Демо-Озон: правдоподобные ответы без обращения к настоящему API.

Используется в тестах и в демо-режиме (OZON_DATA_DEMO=1): можно посмотреть интерфейс и
проверить сбор, ничего не отправляя в магазин. Ответы по форме совпадают с документацией.
"""
import io
import json
import random
import urllib.error
import urllib.parse
from email.message import Message

PRODUCTS = [
    (101, 9001, "SD64-B1", "Карта памяти microSDXC 64 ГБ"),
    (102, 9002, "SD64-B2", "Карта памяти microSDXC 64 ГБ (партия 2)"),
    (103, 9003, "USB32-A", "Флешка USB 3.2 32 ГБ"),
    (104, 9004, "PB20K", "Повербанк 20000 мА·ч"),
]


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

    def __call__(self, req, timeout):
        url = urllib.parse.urlparse(req.full_url)
        path = url.path
        body = json.loads(req.data.decode()) if req.data else {}
        self.calls.append(path)
        if path in self.fail:
            raise _err(req, self.fail[path], "mock failure")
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
                            "description_category_id": 17028922, "type_id": 91565, "created_at": "2026-11-01T10:00:00Z",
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
        if not self.premium_pro and any(m not in ("revenue", "ordered_units") for m in b.get("metrics") or []):
            return _err(r, 403, "metric is not available")
        return {"result": {"data": [], "totals": []}}

    # ---- Performance API ----
    def _api_client_token(self, b, q, r):
        if not self.ads:
            return _err(r, 401, "invalid client")
        return {"access_token": "demo-token", "expires_in": 1800, "token_type": "Bearer"}

    def _api_client_campaign(self, b, q, r):
        return {"list": [{"id": "1", "title": "Демо CPC", "advObjectType": "SKU", "state": "CAMPAIGN_STATE_RUNNING"},
                         {"id": "2", "title": "Оплата за заказ", "advObjectType": "SEARCH_PROMO",
                          "state": "CAMPAIGN_STATE_RUNNING"}], "total": "2"}
