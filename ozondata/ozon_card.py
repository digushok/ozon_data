"""Цена обычного предложения из публичной карточки Ozon, без ключей продавца."""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from http.client import HTTPException

from . import http
from .clients import Counter, _limiter, default_opener


def product_id(url):
    match = re.fullmatch(r"/product/(?:[^/]+-)?(\d+)/?", urllib.parse.urlsplit(url).path)
    return match.group(1) if match else None


class ProductRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urllib.parse.urlsplit(newurl)
        if (url.scheme != "https" or url.netloc not in ("www.ozon.ru", "ozon.ru")
                or product_id(newurl) != product_id(req.full_url)):
            raise http.ApiError(403, "Переход за пределы карточки Ozon")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def rubles(value):
    text = re.sub(r"\s", "", str(value)).replace(",", ".")
    if re.fullmatch(r"\d{1,12}(?:\.\d{1,2})?", text) and float(text) > 0:
        return float(text)


class Card(HTMLParser):
    def __init__(self, sku):
        super().__init__()
        self.sku = str(sku)
        self.script = None
        self.result = None
        self.widget = None
        self.wrong_product = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "link" and a.get("rel") == "canonical":
            sku = product_id(a.get("href") or "")
            if sku and sku != self.sku:
                self.wrong_product = True
        if tag == "script" and a.get("type") == "application/ld+json":
            self.script = []
        if (a.get("id") or "").startswith("state-webPrice-") and a.get("data-state"):
            try:
                widget = json.loads(a["data-state"])
            except ValueError:
                return
            if isinstance(widget, dict) and not widget.get("isUnavailable"):
                value = str(widget.get("price") or "").strip()
                if value.endswith("₽"):
                    self.widget = rubles(value[:-1])

    def handle_data(self, data):
        if self.script is not None:
            self.script.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.script is not None:
            raw, self.script = "".join(self.script), None
            try:
                self.read_product(json.loads(raw))
            except ValueError:
                return

    def read_product(self, data):
        if isinstance(data, list):
            for item in data:
                self.read_product(item)
            return
        if not isinstance(data, dict):
            return
        if "@graph" in data:
            self.read_product(data["@graph"])
        if data.get("@type") != "Product":
            return
        if data.get("sku") and str(data["sku"]) != self.sku:
            self.wrong_product = True
            return
        offer = data.get("offers")
        if isinstance(offer, list) and len(offer) == 1:
            offer = offer[0]
        if not isinstance(offer, dict):
            return
        if str(offer.get("availability")).endswith(("OutOfStock", "Discontinued", "SoldOut")):
            self.result = {"status": "out_of_stock", "in_stock": 0}
            return
        price = rubles(offer.get("price"))
        if offer.get("priceCurrency") == "RUB" and price:
            self.result = {"status": "ok", "price": price, "name": str(data.get("name") or "")}


def parse_card(html, sku):
    card = Card(sku)
    card.feed(html)
    card.close()
    if card.wrong_product:
        return {"status": "wrong_sku"}
    if card.result:
        return card.result
    if card.widget:
        return {"status": "ok", "price": card.widget}
    return {"status": "no_price"}


class OzonCardClient:
    configured = True
    api = "ozon_public"

    def __init__(self, opener=None, sleep=time.sleep):
        self.opener = opener or default_opener()
        self.sleep = sleep
        self.counter = Counter()
        self.limiter = _limiter(self.api, 0.4)

    def detail(self, sku):
        if not re.fullmatch(r"[0-9]{3,15}", str(sku)):
            return {"status": "wrong_sku"}
        req = urllib.request.Request("https://www.ozon.ru/product/%s/" % sku,
                                     headers={"Accept": "text/html", "Accept-Language": "ru-RU"})
        self.limiter.wait("product", self.sleep)
        http.check_stop(self.sleep)
        self.counter.n += 1
        try:
            fetch = self.opener or urllib.request.build_opener(ProductRedirect()).open
            with fetch(req, 15) as response:
                raw = response.read() if self.opener else response.read(8 * 1024 * 1024)
            return parse_card(raw.decode("utf-8", "replace"), sku)
        except urllib.error.HTTPError as exc:
            exc.close()
            return {"status": {404: "not_found", 403: "blocked", 429: "limited"}.get(exc.code, "error")}
        except http.ApiError:
            return {"status": "blocked"}
        except (OSError, ValueError, HTTPException):
            return {"status": "error"}
