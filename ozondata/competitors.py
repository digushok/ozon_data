"""Конкуренты групп SKU: список (dim_competitor), разбор ответа WB, цены по группе за день.

Список задаёт продавец в карточке группы («Группы SKU»). Каждый день сборщик `competitors` сохраняет цены
конкурентов WB в snap_competitor_price; медиана и минимум по группе попадают в витрину (comp_wb_*) и в журнал
событий (competitor_price). Открытого API с ценами чужих товаров у Ozon нет, поэтому цену конкурента на Ozon
вписывает продавец (set_price); она действует MANUAL_DAYS дней и попадает в витрину как comp_ozon_*.
"""
import re
from collections import defaultdict
from datetime import date, timedelta

from . import config, db

MARKETPLACES = ("wb", "ozon")
MANUAL_DAYS = 7          # сколько дней действует вписанная вручную цена Ozon
_WB_URL = re.compile(r"wildberries\.(?:ru|by|kz|am|kg|uz)/catalog/(\d+)", re.I)
_WB_SHORT = re.compile(r"wb\.ru/catalog/(\d+)", re.I)
_OZON_URL = re.compile(r"ozon\.(?:ru|by|kz)/(?:product|context/detail/id)/(?:[^/?#]*-)?(\d+)(?:[/?#]|$)", re.I)


def parse_input(text, marketplace=None):
    """Ссылка или артикул → (marketplace, article, url). Без ссылки число считается nm_id на WB."""
    s = (text or "").strip()
    if not s:
        raise ValueError("Вставьте ссылку на товар WB или Ozon или его артикул")
    m = _WB_URL.search(s) or _WB_SHORT.search(s)
    if m:
        return "wb", m.group(1), s
    m = _OZON_URL.search(s)
    if m:
        return "ozon", m.group(1), s
    if re.fullmatch(r"\d{3,15}", s):
        mp = marketplace if marketplace in MARKETPLACES else "wb"
        return mp, s, None
    if re.search(r"ozon\.(?:ru|by|kz)/t/", s, re.I):
        raise ValueError("Это короткая ссылка Ozon, артикула в ней нет: откройте её и скопируйте адрес из браузера")
    raise ValueError("Не понял ссылку: нужна вида wildberries.ru/catalog/<артикул>/…, ozon.ru/product/…-<артикул>/ "
                     "или сам артикул числом")


# ---------------- разбор ответа WB ----------------

def _rub(v):
    """Цена WB в копейках → ₽."""
    try:
        return round(float(v) / 100, 2) if v is not None else None
    except (TypeError, ValueError):
        return None


def parse_wb(p):
    """Товар из ответа card.wb.ru → поля snap_competitor_price (без ключа и слота)."""
    price = basic = None
    stock = 0
    have_stock = False
    for size in p.get("sizes") or []:
        pr = size.get("price") or {}
        if price is None and pr.get("product"):
            price, basic = _rub(pr.get("product")), _rub(pr.get("basic"))
        for st in size.get("stocks") or []:
            if st.get("qty") is not None:
                have_stock = True
                stock += int(st.get("qty") or 0)
    if price is None and p.get("salePriceU"):              # старый формат (v1/v2): цены у товара
        price, basic = _rub(p.get("salePriceU")), _rub(p.get("priceU"))
    total = p.get("totalQuantity")
    in_stock = int(total) if total is not None else (stock if have_stock else None)
    if in_stock is None and p.get("sizes") is not None and price is None:
        in_stock = 0                                       # карточка есть, цены и остатков нет — не в наличии
    rating = p.get("reviewRating") if p.get("reviewRating") is not None else p.get("rating")
    fb = p.get("nmFeedbacks") if p.get("nmFeedbacks") is not None else p.get("feedbacks")
    return {"name": p.get("name"), "brand": p.get("brand"), "seller": p.get("supplier"),
            "price": price, "price_basic": basic, "in_stock": in_stock,
            "rating": float(rating) if rating is not None else None,
            "feedbacks": int(fb) if fb is not None else None, "status": "ok"}


# ---------------- список ----------------

def active_wb(shop):
    return db.rows("""SELECT * FROM dim_competitor WHERE shop=? AND marketplace='wb' AND COALESCE(active,1)=1
                      ORDER BY group_key, article""", (shop,))


def save(shop, group, text, note=None, marketplace=None):
    if not (group or "").strip():
        raise ValueError("Не выбрана группа")
    mp, art, url = parse_input(text, marketplace)
    have = db.rows("SELECT * FROM dim_competitor WHERE shop=? AND group_key=? AND marketplace=? AND article=?",
                   (shop, group, mp, art))
    row = {"shop": shop, "group_key": group, "marketplace": mp, "article": art, "active": 1}
    if url or not have:
        row["url"] = url or (have[0]["url"] if have else None)
    if note is not None:
        row["note"] = note.strip() or None
    row["added_at"] = have[0]["added_at"] if have else config.iso(config.now_utc())
    db.upsert("dim_competitor", [row])
    return {"marketplace": mp, "article": art, "existed": bool(have)}


def set_price(shop, group, article, price):
    """Цена конкурента на Ozon, вписанная продавцом: снимок за сегодня (повторный ввод в тот же день заменяет)."""
    art = str(article)
    if not db.rows("SELECT 1 FROM dim_competitor WHERE shop=? AND group_key=? AND marketplace='ozon' AND article=?",
                   (shop, group, art)):
        raise ValueError("Такого конкурента на Ozon в группе нет")
    try:
        value = round(float(re.sub(r"[\s₽]", "", str(price)).replace(",", ".")), 2)
    except ValueError:
        raise ValueError("Цена должна быть числом, например 1290")
    if not 0 < value < 1e8:
        raise ValueError("Цена должна быть больше нуля")
    day = config.now_msk().date().isoformat()
    db.upsert("snap_competitor_price", [{
        "shop": shop, "group_key": group, "marketplace": "ozon", "article": art, "slot": day + "T00:00",
        "snapshot_at": config.iso(config.now_utc()), "date_msk": day, "price": value, "status": "ok"}])
    return {"price": value}


def set_active(shop, group, marketplace, article, active):
    db.update("dim_competitor", {"shop": shop, "group_key": group, "marketplace": marketplace, "article": str(article)},
              {"active": 1 if active else 0, "collected_at": config.iso(config.now_utc())})


def set_note(shop, group, marketplace, article, note):
    db.update("dim_competitor", {"shop": shop, "group_key": group, "marketplace": marketplace, "article": str(article)},
              {"note": (note or "").strip() or None, "collected_at": config.iso(config.now_utc())})


def delete(shop, group, marketplace, article):
    """Удалить конкурента вместе с его снимками (для ошибочно добавленных; для паузы — set_active)."""
    c = db.connect()
    args = (shop, group, marketplace, str(article))
    c.execute("DELETE FROM dim_competitor WHERE shop=? AND group_key=? AND marketplace=? AND article=?", args)
    c.execute("DELETE FROM snap_competitor_price WHERE shop=? AND group_key=? AND marketplace=? AND article=?", args)


def listing(shop, group=None):
    """Конкуренты (магазина или группы) с последней ценой и ценой 7 дней назад."""
    q = "SELECT * FROM dim_competitor WHERE shop=?"
    args = [shop]
    if group is not None:
        q += " AND group_key=?"
        args.append(group)
    out = db.rows(q + " ORDER BY group_key, marketplace DESC, added_at, article", args)
    for r in out:
        k = (r["shop"], r["group_key"], r["marketplace"], r["article"])
        last = db.rows("""SELECT * FROM snap_competitor_price WHERE shop=? AND group_key=? AND marketplace=?
                          AND article=? ORDER BY slot DESC LIMIT 1""", k)
        last = last[0] if last else None
        r["last"] = last
        r["week_ago"] = None
        if last:
            d7 = (date.fromisoformat(last["date_msk"]) - timedelta(days=7)).isoformat()
            wk = db.rows("""SELECT date_msk, price, status FROM snap_competitor_price WHERE shop=? AND group_key=?
                            AND marketplace=? AND article=? AND date_msk<=? AND status='ok' AND price>0
                            ORDER BY slot DESC LIMIT 1""", k + (d7,))
            r["week_ago"] = wk[0] if wk else None
        r["collect"] = r["marketplace"] == "wb"
        r["stale"] = bool(not r["collect"] and last and
                          (config.now_msk().date() - date.fromisoformat(last["date_msk"])).days >= MANUAL_DAYS)
    return out


def counts(shop):
    """Группа → число конкурентов (всех и активных)."""
    return {r["group_key"]: {"all": r["n"], "active": r["a"]} for r in db.rows(
        """SELECT group_key, COUNT(*) n, SUM(CASE WHEN COALESCE(active,1)=1 THEN 1 ELSE 0 END) a
           FROM dim_competitor WHERE shop=? GROUP BY group_key""", (shop,))}


# ---------------- цены по группе за день ----------------

def median(v):
    v = sorted(v)
    if not v:
        return None
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def daily_stats(shop, date_from=None, date_to=None, marketplace="wb"):
    """{(группа, дата): {count, min, median, in_stock, at}} — по последнему снимку дня каждого конкурента,
    только status='ok' и price>0."""
    q = """SELECT group_key, article, date_msk, slot, snapshot_at, price, in_stock, status
           FROM snap_competitor_price WHERE shop=? AND marketplace=?"""
    args = [shop, marketplace]
    if date_from:
        q += " AND date_msk>=?"
        args.append(date_from)
    if date_to:
        q += " AND date_msk<=?"
        args.append(date_to)
    last = {}
    for r in db.rows(q + " ORDER BY slot", args):
        last[(r["group_key"], r["date_msk"], r["article"])] = r
    by = defaultdict(list)
    for (g, d, _), r in last.items():
        if r["status"] == "ok" and r["price"] and r["price"] > 0:
            by[(g, d)].append(r)
    out = {}
    for k, lst in by.items():
        prices = [r["price"] for r in lst]
        out[k] = {"count": len(lst), "min": min(prices), "median": round(median(prices), 2),
                  "in_stock": sum(1 for r in lst if (r["in_stock"] or 0) > 0),
                  "at": max(r["snapshot_at"] or "" for r in lst)}
    return out


def manual_stats(shop, date_from=None, date_to=None):
    """Как daily_stats, но по вписанным ценам Ozon: цена действует со дня ввода MANUAL_DAYS дней (или до новой),
    не дальше сегодняшнего дня. У конкурента на паузе остаются только дни самого ввода."""
    active = {(r["group_key"], r["article"]) for r in db.rows(
        "SELECT * FROM dim_competitor WHERE shop=? AND marketplace='ozon' AND COALESCE(active,1)=1", (shop,))}
    hist = defaultdict(dict)
    for r in db.rows("""SELECT group_key, article, date_msk, price FROM snap_competitor_price
                        WHERE shop=? AND marketplace='ozon' AND status='ok' AND price>0 ORDER BY slot""", (shop,)):
        hist[(r["group_key"], r["article"])][r["date_msk"]] = r["price"]
    today = config.now_msk().date()
    by = defaultdict(list)
    for (g, art), days in hist.items():
        entered = sorted(days)
        for i, d in enumerate(entered):
            start = date.fromisoformat(d)
            end = min(start + timedelta(days=MANUAL_DAYS - 1 if (g, art) in active else 0), today)
            if i + 1 < len(entered):
                end = min(end, date.fromisoformat(entered[i + 1]) - timedelta(days=1))
            while start <= end:
                k = start.isoformat()
                if (not date_from or k >= date_from) and (not date_to or k <= date_to):
                    by[(g, k)].append(days[d])
                start += timedelta(days=1)
    return {k: {"count": len(v), "min": min(v), "median": round(median(v), 2)} for k, v in by.items()}


def stock_by_day(shop, date_from=None, date_to=None, marketplace="wb"):
    """{(группа, дата): {артикул: 1 — в наличии, 0 — нет}} — по последнему снимку дня, только status='ok'."""
    q = """SELECT group_key, article, date_msk, slot, in_stock, status, snapshot_at
           FROM snap_competitor_price WHERE shop=? AND marketplace=?"""
    args = [shop, marketplace]
    if date_from:
        q += " AND date_msk>=?"
        args.append(date_from)
    if date_to:
        q += " AND date_msk<=?"
        args.append(date_to)
    last = {}
    for r in db.rows(q + " ORDER BY slot", args):
        last[(r["group_key"], r["date_msk"], r["article"])] = r
    out = defaultdict(dict)
    for (g, d, art), r in last.items():
        if r["status"] == "ok":
            out[(g, d)][art] = 1 if (r["in_stock"] or 0) > 0 else 0
    return dict(out)


def in_stock_change(shop, date_from, date_to):
    """{(группа, дата): изменение числа конкурентов в наличии к предыдущему календарному дню} — только когда
    снимок есть и вчера, и сегодня (сравниваются одни и те же артикулы — добавленный конкурент не считается)."""
    d0 = (date.fromisoformat(date_from) - timedelta(days=1)).isoformat()
    st = stock_by_day(shop, d0, date_to)
    out = {}
    for (g, d), arts in st.items():
        if d < date_from:
            continue
        prev = st.get((g, (date.fromisoformat(d) - timedelta(days=1)).isoformat()))
        if prev is None:
            continue
        common = set(arts) & set(prev)
        out[(g, d)] = sum(arts[a] for a in common) - sum(prev[a] for a in common)
    return out
