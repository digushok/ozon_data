"""Разбор отчётов Performance API.

Состав колонок асинхронных отчётов в документации не описан, а формат бывает разный:
JSON ({"<id кампании>": {"report": {"rows": [...]}}} или {"rows": [...]}), CSV с русскими
заголовками (разделитель «;», числа вида «1 234,56») и ZIP с CSV на каждую кампанию.
Поэтому колонки распознаются по списку известных имён (английских из JSON и русских из CSV),
а всё нераспознанное сохраняется как есть в extra_json — ничего не теряется.
"""
import csv
import io
import json
import re
import zipfile
from datetime import datetime
from functools import lru_cache
from itertools import chain, islice

from . import config


@lru_cache(maxsize=1024)
def norm_key(k):
    k = str(k).strip().lower().replace("ё", "е").replace("₽", "rub").replace("%", "pct")
    return re.sub(r"[^0-9a-zа-я]", "", k)


def ru_num(v):
    """'1 234,56' / '12,5%' / '1234.5' / 12 → float; пусто → None."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("\xa0", "").replace(" ", "").replace("%", "").replace("₽", "")
    if s in ("", "-", "—"):
        return None
    if "," in s and "." in s:
        s = s.replace(",", "")
    s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def ru_date(v):
    """'01.12.2026' / '2026-12-01' / '2026-12-01T21:00:00Z' → '2026-12-01' (по Москве)."""
    if not v:
        return None
    s = str(v).strip()
    m = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})", s)
    if m:
        return "%s-%s-%s" % (m.group(3), m.group(2), m.group(1))
    if re.match(r"^\d{4}-\d{2}-\d{2}T", s) and (s.endswith("Z") or re.search(r"[+-]\d{2}:?\d{2}$", s)):
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(config.MSK).date().isoformat()
        except ValueError:
            pass
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else None


def _aliases(d):
    return {norm_key(a): canon for canon, names in d.items() for a in names}


SKU_DAY = _aliases({
    "date": ["date", "дата", "day", "день"],
    "sku": ["sku", "skuid", "ozonsku", "idтовара"],
    "campaign_id": ["campaignid", "campaign_id", "idкампании"],
    "title": ["title", "name", "наименование", "название", "названиетовара", "товар", "productname"],
    "price": ["price", "цена", "ценатовара", "ценатовараrub", "ценаrub"],
    "views": ["views", "показы", "impressions", "shows"],
    "clicks": ["clicks", "клики"],
    "to_cart": ["tocart", "вкорзину", "корзина", "addtocart"],
    "expense": ["moneyspent", "expense", "расход", "расходrub", "расходrubсндс", "расходсндсrub", "spent"],
    "orders": ["orders", "заказы", "заказышт", "ordersqty"],
    "sales": ["ordersmoney", "sales", "продажи", "продажиrub", "заказыrub", "выручкаrub", "выручка"],
    "model_orders": ["modelorders", "modelsorders", "заказымодели", "заказымоделишт"],
    "model_sales": ["modelsales", "modelsmoney", "ordersmodelmoney", "modelordersmoney", "продажимоделиrub",
                    "заказымоделиrub", "выручкасзаказовмоделиrub", "выручкасзаказовмодели"],
    "avg_cpc": ["avgcpc", "avgbid", "срцпк", "средняястоимостьклика", "средняястоимостькликаrub",
                "средняяценакликаrub", "средняяценаклика", "cpc"],
    "ctr": ["ctr", "ctrpct"],
    "drr": ["drr", "дрр", "дррpct"],
})

CAMPAIGN_DAY = _aliases({
    "campaign_id": ["id", "campaignid", "idкампании", "кампания"],
    "title": ["title", "name", "название", "названиекампании"],
    "date": ["date", "дата", "day"],
    "views": ["views", "показы"],
    "clicks": ["clicks", "клики"],
    "expense": ["moneyspent", "expense", "расход", "расходrub"],
    "expense_bonus": ["bonusspent", "расходбонусов", "расходбонусовrub", "bonus"],
    "expense_account": ["prepaymentspent", "расходсабонентскогосчета", "расходсосчета", "prepayment"],
    "avg_bid": ["avgbid", "средняяставка", "средняяставкаrub"],
    "orders": ["orders", "заказы", "заказышт"],
    "orders_money": ["ordersmoney", "заказыrub", "продажиrub"],
})

CPO_ORDER = _aliases({
    "date": ["date", "дата", "orderdate", "датазаказа"],
    "order_id": ["orderid", "idзаказа", "id"],
    "order_number": ["ordernumber", "номерзаказа", "postingnumber", "number"],
    "sku": ["sku"],
    "adv_sku": ["advsku", "skuпродвигаемоготовара", "promotedsku", "promotionsku", "advertisedsku"],
    "offer_id": ["offerid", "артикул", "article", "vendorcode"],
    "title": ["title", "name", "наименование", "названиетовара", "название"],
    "source": ["source", "источникзаказа", "источник", "ordersource"],
    "quantity": ["quantity", "количество", "qty", "count"],
    "price": ["price", "стоимость", "стоимостьrub", "cost"],
    "sale_price": ["saleprice", "стоимостьпродажи", "стоимостьпродажиrub", "sellingprice"],
    # JSON «все товары» (проверено 16.12.2026): bid — ставка в %, abs_bid — ставка в ₽, adv_money_spent — расход
    "bid_percent": ["bidpercent", "bidpct", "ставкаpct", "bidvaluepct", "ставкапроцент", "bid"],
    "bid_rub": ["absbid", "bidvalue", "ставкаrub", "bidmoney", "ставка"],
    "expense": ["moneyspent", "advmoneyspent", "expense", "расход", "расходrub", "spent"],
})

TEXT_FIELDS = {"date", "title", "campaign_id", "order_id", "order_number", "offer_id", "source"}
INT_FIELDS = {"sku", "adv_sku"}


def normalize(row, aliases):
    """Строка отчёта → (известные поля, остальное)."""
    out, extra = {}, {}
    for k, v in row.items():
        canon = aliases.get(norm_key(k))
        if not canon or canon in out:
            if v not in (None, ""):
                extra[k] = v
            continue
        if canon == "date":
            out[canon] = ru_date(v)
        elif canon in INT_FIELDS:
            n = ru_num(v)
            out[canon] = int(n) if n is not None else None
        elif canon in TEXT_FIELDS:
            out[canon] = None if v in (None, "") else str(v).strip()
        else:
            out[canon] = ru_num(v)
    return out, extra


def _is_row(d):
    return isinstance(d, dict) and d and not any(isinstance(v, (dict, list)) for v in d.values())


def iter_rows(obj, campaign=None):
    """(id кампании или None, строка-словарь) из любого вложенного JSON."""
    if isinstance(obj, list):
        for x in obj:
            if _is_row(x):
                yield campaign, x
            else:
                yield from iter_rows(x, campaign)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("totals", "total", "summary"):
                continue
            cid = k if re.fullmatch(r"\d{3,}", str(k)) else campaign
            if isinstance(v, (dict, list)):
                yield from iter_rows(v, cid)


def _csv_rows(text):
    """CSV Озона: иногда перед заголовком строка с названием отчёта, в конце — «Всего»."""
    text = text.lstrip("﻿")
    lines = io.StringIO(text, newline=None)
    sample = list(islice(lines, 5))
    delim = ";" if sum(l.count(";") for l in sample) >= sum(l.count(",") for l in sample) else ","
    lines.seek(0)
    reader = csv.reader((line.rstrip("\n") for line in lines), delimiter=delim)
    rows = list(islice(reader, 10))
    hi = 0
    for i, r in enumerate(rows[:10]):
        if len([c for c in r if c.strip()]) >= 3:
            hi = i
            break
    header = [h.strip() for h in rows[hi]] if rows else []
    for r in chain(rows[hi + 1:], reader):
        if not any(c.strip() for c in r):
            continue
        first = (r[0] if r else "").strip().lower()
        if first.startswith(("всего", "итого", "total")):
            continue
        yield dict(zip(header, r))


def parse_csv(text):
    return list(_csv_rows(text))


def iter_report(data):
    """Поток строк отчёта. Для ZIP в памяти только один вложенный файл."""
    if not data:
        return
    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in z.namelist():
                cid = re.match(r"(\d+)", name.rsplit("/", 1)[-1])
                for c, r in iter_report(z.read(name)):
                    yield c or (cid.group(1) if cid else None), r
        return
    text = data.decode("utf-8-sig", "replace").strip()
    if text[:1] in "{[":
        try:
            obj = json.loads(text)
        except ValueError:
            pass
        else:
            yield from iter_rows(obj)
            return
    for row in _csv_rows(text):
        yield None, row


def decode(data):
    """Байты отчёта → список (id кампании, строка)."""
    return list(iter_report(data))
