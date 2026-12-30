"""Клиенты Seller API и Performance API для одного магазина."""
import base64
import os
import threading
import time
import urllib.parse

from . import config, http, raw

# Свои лимиты методов из документации (секунд между запросами).
SELLER_METHOD_INTERVAL = {
    "/v1/analytics/data": 61,
    "/v1/analytics/turnover/stocks": 61,
    "/v1/report/discounted/create": 61,
    "/v3/supply-order/list": 2.1,     # 1800 в час
    "/v3/supply-order/get": 2.1,
    "/v1/supply-order/bundle": 1.0,          # лимит в документации не указан — бережно
    "/v1/supply-order/act/product/get": 2.1,   # 1.0 упирался в «лимит запросов в секунду»
    "/v2/products/stocks": 0.8,
    "/v1/analytics/stocks": 2.0,             # лимит не опубликован, без паузы — 429
}

_limiters = {}
_perf_tokens = {}       # (client_id, secret, opener) → (токен, до когда)
_limiters_lock = threading.Lock()
_demo = None


def default_opener():
    """В демо-режиме (OZON_DATA_DEMO=1) все запросы идут в демо-Озон внутри программы."""
    global _demo
    if os.environ.get("OZON_DATA_DEMO") == "1":
        if _demo is None:
            from .mock import MockOzon
            _demo = MockOzon()
        return _demo
    return None


def _limiter(key, rate, per_method=None):
    with _limiters_lock:
        if key not in _limiters:
            _limiters[key] = http.RateLimiter(rate, per_method)
        return _limiters[key]


class Counter:
    def __init__(self):
        self.n = 0
        self._lock = threading.Lock()

    def add(self):          # один блок может ходить в Озон несколькими потоками (util.ahead)
        with self._lock:
            self.n += 1


class SellerClient:
    api = "seller"

    def __init__(self, shop, run_id=None, opener=None, save_raw=True, sleep=time.sleep):
        self.shop = shop
        self.code = shop["code"]
        self.run_id = run_id
        self.opener = opener or default_opener()
        self.save_raw = save_raw
        self.sleep = sleep
        self.counter = Counter()
        self.limiter = _limiter("seller:" + str(shop.get("client_id")), 20.0, SELLER_METHOD_INTERVAL)

    @property
    def configured(self):
        return bool(self.shop.get("client_id") and self.shop.get("api_key"))

    def call(self, verb, path, body=None, retries=6):
        if not self.configured:
            raise http.ApiError(0, "не заданы Client-Id и API-ключ", path)
        http.check_stop(self.sleep)
        self.limiter.wait(path, self.sleep)
        self.counter.add()

        def keep(status, parsed, _raw, _h):
            if self.save_raw:
                raw.save(self.code, self.api, path, body, parsed, status, self.run_id, json_bytes=_raw)

        _, parsed, _, _ = http.request(
            config.SELLER_BASE + path, verb,
            {"Client-Id": str(self.shop["client_id"]), "Api-Key": self.shop["api_key"]},
            body, opener=self.opener, on_response=keep, label=path, retries=retries, sleep=self.sleep,
            retry_429=path != "/v1/supply-order/act/product/get")  # при лимите сборщик откладывает акты
        return parsed if parsed is not None else {}

    def post(self, path, body=None, retries=6):
        return self.call("POST", path, body if body is not None else {}, retries)

    def get(self, path, retries=6):
        return self.call("GET", path, None, retries)

    def download(self, url, retries=6):
        """Файл готового отчёта (ссылка из /v1/report/info) — без ключей, байты как есть."""
        http.check_stop(self.sleep)
        self.counter.add()
        _, _, rawb, _ = http.request(url, "GET", {"Accept": "*/*"}, None, opener=self.opener,
                                     label="файл отчёта", retries=retries, sleep=self.sleep)
        return rawb


class PerformanceClient:
    """Рекламный API: OAuth client_credentials, токен живёт 30 минут."""
    api = "performance"

    def __init__(self, shop, run_id=None, opener=None, save_raw=True, sleep=time.sleep):
        self.shop = shop
        self.code = shop["code"]
        self.run_id = run_id
        self.opener = opener or default_opener()
        self.save_raw = save_raw
        self.sleep = sleep
        self.counter = Counter()
        self.token = None
        self.token_until = 0
        self.limiter = _limiter("perf:" + str(shop.get("perf_client_id")), 5.0)

    @property
    def configured(self):
        return bool(self.shop.get("perf_client_id") and self.shop.get("perf_client_secret"))

    def _token(self):
        if self.token and time.time() < self.token_until:
            return self.token
        key = (self.shop.get("perf_client_id"), self.shop.get("perf_client_secret"), id(self.opener))
        with _limiters_lock:          # токен общий на аккаунт: у каждого блока свой клиент, токен — один
            hit = _perf_tokens.get(key)
        if hit and time.time() < hit[1]:
            self.token, self.token_until = hit
            return self.token
        if not self.configured:
            raise http.ApiError(0, "не заданы client_id и client_secret Performance API", "/api/client/token")
        self.counter.add()
        _, parsed, _, _ = http.request(
            config.PERF_BASE + "/api/client/token", "POST", {},
            {"client_id": self.shop["perf_client_id"], "client_secret": self.shop["perf_client_secret"],
             "grant_type": "client_credentials"},
            opener=self.opener, label="/api/client/token", sleep=self.sleep)
        self.token = parsed["access_token"]
        self.token_until = time.time() + int(parsed.get("expires_in") or 1800) - 120
        with _limiters_lock:
            _perf_tokens[key] = (self.token, self.token_until)
        return self.token

    def call(self, verb, path, params=None, body=None, raw_bytes=False):
        url = config.PERF_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        http.check_stop(self.sleep)
        self.limiter.wait(path, self.sleep)
        self.counter.add()

        def keep(status, parsed, rawb, _h):
            if self.save_raw:
                if parsed is not None and "_text" not in (parsed or {}):
                    saved = parsed
                elif rawb[:2] == b"PK":          # ZIP с отчётами — сохраняем байты как есть
                    saved = {"_base64": base64.b64encode(rawb).decode()}
                else:
                    saved = {"_text": rawb.decode("utf-8", "replace")}
                raw.save(self.code, self.api, path, {"params": params, "body": body}, saved, status, self.run_id,
                         json_bytes=rawb if saved is parsed else None)

        _, parsed, rawb, _ = http.request(url, verb, {"Authorization": "Bearer " + self._token()}, body,
                                          opener=self.opener, on_response=keep, label=path, sleep=self.sleep)
        return rawb if raw_bytes else (parsed if parsed is not None else {})

    def get(self, path, params=None, raw_bytes=False):
        return self.call("GET", path, params=params, raw_bytes=raw_bytes)

    def post(self, path, body=None, raw_bytes=False):
        return self.call("POST", path, body=body if body is not None else {}, raw_bytes=raw_bytes)


class WbClient:
    """Открытая карточка товара Wildberries (без ключа): цены, остаток, рейтинг по артикулам nm_id.

    Адрес неофициальный — config.WB_CARD_URL; если он ответил 404, один раз пробуем WB_CARD_FALLBACK.
    Не чаще одного запроса в WB_INTERVAL секунд на всю программу (лимит общий для всех магазинов).
    """
    api = "wb_public"
    configured = True
    WB_INTERVAL = 2.5
    HEADERS = {"Accept": "application/json", "User-Agent": "Mozilla/5.0 (compatible; ozon-data-collector)"}

    def __init__(self, shop=None, run_id=None, opener=None, save_raw=True, sleep=time.sleep):
        self.shop = shop or {}
        self.code = self.shop.get("code") or "wb"
        self.run_id = run_id
        self.opener = opener or default_opener()
        self.save_raw = save_raw
        self.sleep = sleep
        self.counter = Counter()
        self.limiter = _limiter("wb_public", 1.0 / self.WB_INTERVAL)

    def url(self, base, nms):
        q = urllib.parse.urlencode({"appType": 1, "curr": "rub", "dest": config.WB_DEST, "spp": 30,
                                    "hide_dtype": 13, "ab_testing": "false", "lang": "ru"})
        return "%s?%s&nm=%s" % (base, q, ";".join(str(n) for n in nms))

    def detail(self, nms, retries=3):
        """Карточки по списку nm_id → список товаров из ответа (как есть)."""
        last = None
        for base in dict.fromkeys([config.WB_CARD_URL, config.WB_CARD_FALLBACK]):
            path = urllib.parse.urlsplit(base).path
            http.check_stop(self.sleep)
            self.limiter.wait("wb", self.sleep)
            self.counter.add()

            def keep(status, parsed, _raw, _h, path=path):
                if self.save_raw:
                    raw.save(self.code, self.api, path, {"nm": list(nms)}, parsed, status, self.run_id, json_bytes=_raw)
            try:
                _, parsed, _, _ = http.request(self.url(base, nms), "GET", self.HEADERS, None, opener=self.opener,
                                               on_response=keep, label="WB " + path, retries=retries,
                                               sleep=self.sleep, timeout=30)
            except http.ApiError as e:
                if e.status == 404:          # адрес сменился — пробуем запасной
                    last = e
                    continue
                raise
            return products_of(parsed)
        raise last


def products_of(parsed):
    """Список товаров из ответа WB: v4 — {"products": [...]}, v2 — {"data": {"products": [...]}}."""
    if not isinstance(parsed, dict):
        return []
    if isinstance(parsed.get("products"), list):
        return parsed["products"]
    data = parsed.get("data")
    if isinstance(data, dict) and isinstance(data.get("products"), list):
        return data["products"]
    return []
