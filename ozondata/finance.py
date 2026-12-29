"""Финансы: разбивка начислений Озона по статьям, себестоимость, НДС и налог, чистая прибыль.

Деньги считаются от итога каждого начисления (hist_accrual, line=total) — это то, что Озон зачислил или списал.
Разбивка на статьи (продажи, комиссия, логистика, баллы, хранение, реклама, прочее) — по строкам начисления;
что не разложилось по строкам, попадает в «прочее», так что статьи всегда складываются в итог.

Дата — дата начисления (продажа засчитывается, когда Озон её начислил, обычно после доставки), а не дата заказа.

Налог — по настройке магазина (shops.json, «Настройки → Налоги»):
  mode: none — не считать; income — % от выручки (УСН «доходы»); profit — % от прибыли (УСН «доходы минус
  расходы», с минимальным налогом min_rate % от выручки); vat — ставка НДС, % (выделяется из выручки).
"""
import logging
from collections import OrderedDict, defaultdict
from itertools import groupby
import threading

from . import config, db, shops

log = logging.getLogger("ozondata.finance")

BUCKET_TITLES = [
    ("revenue", "Продажи минус возвраты (оплатил покупатель + баллы и партнёрские программы от Озона)"),
    ("commission", "Комиссия Озона"),
    ("logistics", "Логистика и доставка"),
    ("bonus", "Баллы, соинвестирование, партнёрские программы"),
    ("storage", "Хранение и размещение"),
    ("ads", "Реклама и продвижение (списано Озоном)"),
    ("services", "Прочие услуги Озона"),
]
TAX_DEFAULT = {"mode": "none", "rate": 6.0, "min_rate": 1.0, "vat": 0.0}
TAX_MODES = {"none": "не считать", "income": "% от выручки (УСН «доходы»)",
             "profit": "% от прибыли (УСН «доходы минус расходы»)"}


def tax_of(shop_code):
    s = shops.get(shop_code) or {}
    t = dict(TAX_DEFAULT)
    t.update(s.get("tax") or {})
    return t


def types():
    return {r["type_id"]: r for r in db.rows("SELECT * FROM dim_accrual_type")}


def _bucket(tp, type_id, fallback):
    from .collectors.finance import bucket_of
    t = tp.get(type_id)
    if t:      # по названию заново: в старых базах bucket записан по английскому коду и весь ушёл в «прочее»
        return bucket_of(t.get("name"), t.get("description"))
    return fallback


def decompose(lines, tp):
    """Строки одного начисления → [(sku|None, статья, сумма)], штуки по SKU (со знаком: возврат — минус)."""
    total = next((l["amount"] for l in lines if l["kind"] == "total"), 0.0) or 0.0
    parts, qty = [], {}
    prod = defaultdict(dict)
    svc = defaultdict(float)
    for l in lines:
        k = l["kind"]
        if k in ("seller_price", "sale_price", "sale_amount", "sale_commission", "commission", "bonus",
                 "coinvestment", "delivery_total"):
            prod[l["sku"]][k] = (prod[l["sku"]].get(k) or 0) + (l["amount"] or 0)
            prod[l["sku"]].setdefault("_q", l["quantity"] or 0)
        elif k == "delivery_service":
            svc[l["sku"]] += l["amount"] or 0
            prod[l["sku"]].setdefault("_q", l["quantity"] or 0)
        elif k == "item_fee":
            parts.append((l["sku"], _bucket(tp, l["type_id"], "services"), l["amount"] or 0))
        elif k in ("non_item_fee", "container_fee"):
            parts.append((None, _bucket(tp, l["type_id"], "logistics" if k == "container_fee" else "services"),
                          l["amount"] or 0))
    weights = {}
    for sku, p in prod.items():
        # Продажа = сколько реализовано: заплатил покупатель (sale_price) + баллы за скидки и партнёрские программы,
        # которые доплатил Озон (bonus, coinvestment). seller_price — цена продавца до акций, она бывает в 1,5–3 раза
        # выше (проверено на начислениях 11–12.2026: итог = sale_price + bonus + coinvestment + комиссия + логистика).
        # Баллы отдельной статьёй больше не идут: они уже в продаже (раньше шли и в продажу по seller_price, и в
        # «баллы», а разница уходила минусом в «прочее»).
        if "sale_price" in p:
            rev = p["sale_price"] + (p.get("bonus") or 0) + (p.get("coinvestment") or 0)
        elif "sale_amount" in p:
            rev = p["sale_amount"]
        else:
            rev = p.get("seller_price") or 0
        com = p["commission"] if "commission" in p else (p.get("sale_commission") or 0)
        log_ = p["delivery_total"] if "delivery_total" in p else svc.get(sku, 0)
        parts += [(sku, "revenue", rev), (sku, "commission", com), (sku, "logistics", log_)]
        # штуки — только у продажи/возврата (есть цена товара). Отдельное начисление за логистику
        # (доставка, обратная логистика, приём возврата) тоже несёт quantity, но товар не продан и не возвращён —
        # раньше по знаку итога (минус) оно считалось возвратом и давало себестоимость с плюсом.
        price = next((p[k] for k in ("seller_price", "sale_amount", "sale_price") if p.get(k)), 0)
        qty[sku] = (p.get("_q") or 0) * (1 if price > 0 else -1) if price else 0
        weights[sku] = abs(rev)
    rest = round(total - sum(a for _, _, a in parts), 2)
    if abs(rest) >= 0.01:
        skus = [s for s in weights] or sorted({s for s, _, _ in parts if s is not None}, key=str)
        if skus:
            w = sum(weights.get(s, 0) for s in skus)
            for s in skus:
                share = weights.get(s, 0) / w if w else 1 / len(skus)
                parts.append((s, "services", rest * share))
        else:
            parts.append((None, "services", rest))
    return parts, qty


def _accruals(shop, date_from, date_to):
    # Индекс (shop,date_msk). Сортировка внутри дня, не за весь период в Python.
    rows = db.stream("""SELECT accrual_id, date_msk, sku, quantity, kind, type_id, amount
                        FROM hist_accrual WHERE shop=? AND date_msk BETWEEN ? AND ?
                        ORDER BY date_msk, accrual_id, rowid""", (shop, date_from, date_to))
    for _, lines in groupby(rows, key=lambda r: (r["date_msk"], r["accrual_id"])):
        yield list(lines)


# Храним только суммы, без позиций и SKU. Дневные версии меняются в той же
# транзакции, что и начисления. Дни без отметки загрузки считаем заново.
_cache = OrderedDict()
_summary_lock = threading.Lock()


def _totals(shop, start, end, tp):
    signature = tuple(sorted((str(i), t.get("name"), t.get("description")) for i,t in tp.items()))
    versions = {r["date_msk"]: (r["revision"] or r["collected_at"]) for r in db.stream(
        "SELECT date_msk,revision,collected_at FROM fin_days WHERE shop=? AND date_msk BETWEEN ? AND ?",
        (shop,start,end))}
    result = {}
    # Не перечисляем даты в Python на основании непроверенных границ запроса.
    days = db.stream("""SELECT DISTINCT date_msk FROM hist_accrual
                        WHERE shop=? AND date_msk BETWEEN ? AND ? ORDER BY date_msk""", (shop,start,end))
    for row in days:
        d = row["date_msk"]
        key = (config.DB_PATH,shop,d)
        tag = versions.get(d)
        cached = _cache.get(key)
        if tag and cached and cached[:2] == (tag,signature):
            _cache.move_to_end(key)
            amounts = cached[2]
        else:
            amounts = defaultdict(float)
            for lines in _accruals(shop,d,d):
                parts, _ = decompose(lines,tp)
                amounts["_total"] += next((l["amount"] for l in lines if l["kind"]=="total"),0) or 0
                for sku,k,v in parts:
                    amounts[k] += v
                    if sku is None:
                        amounts["_no_sku"] += v
            if tag:
                _cache[key] = (tag,signature,amounts)
                _cache.move_to_end(key)
                if len(_cache)>1024:
                    _cache.popitem(last=False)
        for k,v in amounts.items():
            result[k] = result.get(k,0.) + v
    return defaultdict(float,result)


def sku_days(shop, date_from, date_to):
    """(sku, дата) → суммы по статьям для витрины (без начислений без товара)."""
    tp = types()
    out = defaultdict(lambda: defaultdict(float))
    for lines in _accruals(shop, date_from, date_to):
        d = lines[0]["date_msk"]
        parts, qty = decompose(lines, tp)
        for sku, b, a in parts:
            if sku is not None:
                out[(sku, d)][b] += a
        for sku, q in qty.items():
            if sku is not None:
                out[(sku, d)]["qty"] += q
    return out


def cabinet_costs(shop):
    """Себестоимость из ЛК (dim_cost_cabinet): SKU → ₽ за шт."""
    return {r["sku"]: r["cost"] for r in db.rows(
        "SELECT sku, cost FROM dim_cost_cabinet WHERE shop=? AND cost > 0", (shop,))}


def costs(shop):
    """SKU → себестоимость: вписанная вручную, а если её нет — из ЛК Озона."""
    out = cabinet_costs(shop)
    out.update({r["sku"]: r["cost"] for r in db.rows(
        "SELECT sku, cost FROM dim_cost WHERE shop=? AND cost IS NOT NULL", (shop,))})
    return out


def sync_cabinet_costs(shop):
    """Себестоимость из ЛК по последнему снимку цен → dim_cost_cabinet. → True, если что-то изменилось.

    В ЛК её указывают в цене товара (net_price в /v5/product/info/prices); снимок цен — раз в час.
    """
    last = db.rows("""SELECT p.sku, p.product_id, p.offer_id, p.net_price, p.slot FROM snap_price p
                      JOIN (SELECT product_id, MAX(slot) slot FROM snap_price WHERE shop=? GROUP BY product_id) m
                        ON m.product_id=p.product_id AND m.slot=p.slot
                      WHERE p.shop=? AND p.sku IS NOT NULL""", (shop, shop))
    if not last:
        return False
    old = {r["sku"]: r for r in db.rows("SELECT sku, cost, changed_at FROM dim_cost_cabinet WHERE shop=?", (shop,))}
    now = config.iso(config.now_utc())
    up, changed = [], False
    for r in last:
        v = round(r["net_price"], 2) if r["net_price"] and r["net_price"] > 0 else None
        o = old.get(r["sku"])
        same = o is not None and o["cost"] == v
        if not same and (o is not None or v is not None):
            changed = True
        up.append({"shop": shop, "sku": r["sku"], "product_id": r["product_id"], "offer_id": r["offer_id"],
                   "cost": v, "slot": r["slot"], "changed_at": o["changed_at"] if same else now})
    db.upsert("dim_cost_cabinet", up)
    return changed


def mart_values(shop, date_from, date_to, ads_by_key):
    """Колонки финансов для mart_daily_sku. ads_by_key: (sku, дата) → расход на рекламу (рекламный кабинет)."""
    days = sku_days(shop, date_from, date_to)
    if not days:
        return {}
    cost = costs(shop)
    t = tax_of(shop)
    vat_k = t["vat"] / (100 + t["vat"]) if t["vat"] else 0
    out = {}
    for (sku, d), b in days.items():
        rev = b["revenue"]
        payout = sum(v for k, v in b.items() if k not in ("qty", "ads"))   # реклама — из рекламного кабинета
        q = b["qty"]
        c = cost.get(sku)
        cogs = q * c if c is not None else 0.0
        ads = ads_by_key.get((sku, d)) or 0.0
        vat = rev * vat_k
        if t["mode"] == "income":
            tax = (rev - vat) * t["rate"] / 100
        elif t["mode"] == "profit":
            tax = (payout - cogs - ads - vat) * t["rate"] / 100
        else:
            tax = 0.0
        out[(sku, d)] = {
            "fin_revenue": round(rev, 2), "fin_qty": round(q, 2), "fin_commission": round(b["commission"], 2),
            "fin_logistics": round(b["logistics"], 2),
            "fin_services": round(b["bonus"] + b["storage"] + b["services"], 2), "fin_payout": round(payout, 2),
            "cogs": round(cogs, 2), "cogs_missing_qty": round(q, 2) if c is None and q else 0,
            "vat": round(vat, 2), "tax": round(tax, 2), "profit": round(payout - cogs - ads - vat - tax, 2)}
        out[(sku, d)]["profit_margin"] = round(out[(sku, d)]["profit"] / rev * 100, 2) if rev else None
    return out


def summary(shop, date_from, date_to, prepared=None):
    """Отчёт о прибыли магазина за период (по датам начислений)."""
    b = prepared
    if b is None:
        with _summary_lock:
            b = _totals(shop,date_from,date_to,types())
    total, no_sku = b["_total"], b["_no_sku"]
    m = db.rows("""SELECT SUM(cogs) cogs, SUM(cogs_missing_qty) miss, SUM(ads_expense) ads, SUM(fin_qty) q
                   FROM mart_daily_sku WHERE shop=? AND date_msk BETWEEN ? AND ?""", (shop, date_from, date_to))[0]
    # Товары (SKU), у которых за период продано без себестоимости: «не задана у 3 510 шт» читалось как 3 510 товаров.
    miss_skus = [r["sku"] for r in db.rows("""SELECT sku FROM mart_daily_sku WHERE shop=? AND date_msk BETWEEN ? AND ?
                                               GROUP BY sku HAVING SUM(cogs_missing_qty) > 0 ORDER BY sku""",
                                            (shop, date_from, date_to))]
    ads_in_acc = abs(b["ads"]) >= 0.01
    perf_ads = 0.0 if ads_in_acc else (m["ads"] or 0.0)
    cogs = m["cogs"] or 0.0
    t = tax_of(shop)
    rev = b["revenue"]
    vat = rev * t["vat"] / (100 + t["vat"]) if t["vat"] else 0.0
    pbt = total - perf_ads - cogs - vat
    if t["mode"] == "income":
        tax = (rev - vat) * t["rate"] / 100
    elif t["mode"] == "profit":
        tax = max(max(pbt, 0) * t["rate"] / 100, (rev - vat) * t["min_rate"] / 100)
    else:
        tax = 0.0
    net = pbt - tax
    rows = [{"key": k, "title": title, "amount": round(b[k], 2)} for k, title in BUCKET_TITLES]
    return {"shop": shop, "from": date_from, "to": date_to, "lines": rows, "payout": round(total, 2),
            "no_sku": round(no_sku, 2), "ads_in_accruals": ads_in_acc, "perf_ads": round(perf_ads, 2),
            "qty": round(m["q"] or 0, 2), "cogs": round(cogs, 2), "cogs_missing_qty": round(m["miss"] or 0, 2),
            "cogs_missing_skus": miss_skus,
            "vat": round(vat, 2), "tax": round(tax, 2), "profit_before_tax": round(pbt, 2), "net": round(net, 2),
            "margin": round(net / rev * 100, 2) if rev else None, "tax_settings": t,
            "loaded_from": (db.rows("SELECT MIN(date_msk) d FROM fin_days WHERE shop=?", (shop,))[0]["d"]),
            "loaded_to": (db.rows("SELECT MAX(date_msk) d FROM fin_days WHERE shop=?", (shop,))[0]["d"])}


def by_items(shop, date_from, date_to, level="group"):
    col = "COALESCE(group_key, 'без группы')" if level == "group" else "sku"
    rows = db.rows("""SELECT %s AS item, MAX(offer_id) offer_id, MAX(name) name, COUNT(DISTINCT sku) skus,
                             SUM(fin_qty) qty, SUM(fin_revenue) revenue, SUM(fin_commission) commission,
                             SUM(fin_logistics) logistics, SUM(fin_services) services, SUM(fin_payout) payout,
                             SUM(ads_expense) ads, SUM(cogs) cogs, SUM(cogs_missing_qty) miss, SUM(vat) vat,
                             SUM(tax) tax, SUM(profit) profit
                      FROM mart_daily_sku WHERE shop=? AND date_msk BETWEEN ? AND ? AND fin_payout IS NOT NULL
                      GROUP BY 1 ORDER BY SUM(profit) DESC""" % col, (shop, date_from, date_to))
    for r in rows:
        for k in list(r):
            if isinstance(r[k], float):
                r[k] = round(r[k], 2)
        r["margin"] = round(r["profit"] / r["revenue"] * 100, 1) if r["revenue"] else None
        r["unit_profit"] = round(r["profit"] / r["qty"], 2) if (r["qty"] or 0) > 0 else None   # только возвраты — нет
    return rows


def cost_list(shop):
    """Все SKU магазина + проданные, которых нет в справочнике (старые карточки): иначе себестоимость им не вписать."""
    return db.rows("""SELECT s.sku, s.offer_id, p.name, g.group_key, c.cost, k.cost cabinet_cost,
                             (SELECT SUM(fin_qty) FROM mart_daily_sku m WHERE m.shop=s.shop AND m.sku=s.sku) sold
                      FROM dim_sku s LEFT JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id
                      LEFT JOIN sku_groups g ON g.shop=s.shop AND g.sku=s.sku
                      LEFT JOIN dim_cost c ON c.shop=s.shop AND c.sku=s.sku
                      LEFT JOIN dim_cost_cabinet k ON k.shop=s.shop AND k.sku=s.sku AND k.cost > 0
                      WHERE s.shop=?
                      UNION ALL
                      SELECT m.sku, MAX(m.offer_id), MAX(m.name), MAX(COALESCE(g.group_key, m.group_key)), MAX(c.cost),
                             MAX(k.cost), SUM(m.fin_qty)
                      FROM mart_daily_sku m
                      LEFT JOIN sku_groups g ON g.shop=m.shop AND g.sku=m.sku
                      LEFT JOIN dim_cost c ON c.shop=m.shop AND c.sku=m.sku
                      LEFT JOIN dim_cost_cabinet k ON k.shop=m.shop AND k.sku=m.sku AND k.cost > 0
                      WHERE m.shop=? AND m.fin_qty IS NOT NULL
                        AND NOT EXISTS (SELECT 1 FROM dim_sku s WHERE s.shop=m.shop AND s.sku=m.sku)
                      GROUP BY m.sku
                      ORDER BY 4, 2""", (shop, shop))


def set_costs(shop, items):
    """items: [{sku, cost}] (cost пусто — удалить). → сколько записано; пересчитывает прибыль в витрине."""
    offers = {r["sku"]: r["offer_id"] for r in db.rows("SELECT sku, offer_id FROM dim_sku WHERE shop=?", (shop,))}
    up, rm = [], []
    for it in items:
        sku = int(it["sku"])
        v = it.get("cost")
        if v in (None, ""):
            rm.append(sku)
            continue
        v = float(str(v).replace(",", ".").replace(" ", ""))
        if v < 0:
            raise ValueError("Себестоимость не может быть меньше нуля")
        up.append({"shop": shop, "sku": sku, "offer_id": offers.get(sku), "cost": round(v, 2)})
    db.upsert("dim_cost", up)
    c = db.connect()
    for sku in rm:
        c.execute("DELETE FROM dim_cost WHERE shop=? AND sku=?", (shop, sku))
    return len(up) + len(rm)


def rebuild_mart(shop):
    """При правке налога и себестоимости меняются только финансовые колонки.
    Считаем из исходных сумм без промежуточного округления, как при обычном сборе."""
    from datetime import date, timedelta
    from . import mart, rfbs
    first = db.rows("SELECT MIN(date_msk) d FROM hist_accrual WHERE shop=?", (shop,))[0]["d"]
    if not first:
        return
    start, end = date.fromisoformat(first), config.now_msk().date()
    excluded = rfbs.skus(shop)
    while end >= start:
        lo = max(start, end - timedelta(days=13))
        bounds = shop, lo.isoformat(), end.isoformat()
        with db.heavy():
            ads = {(r["sku"], r["date_msk"]): r["ads_expense"] for r in db.stream(
                """SELECT sku, date_msk, ads_expense FROM mart_daily_sku
                   WHERE shop=? AND date_msk BETWEEN ? AND ?""", bounds)}
            values = mart_values(*bounds, ads)
            if any(k not in ads and k[0] not in excluded for k in values):
                mart.rebuild(*bounds)  # пропуск после прерванной загрузки
            else:
                db.upsert("mart_daily_sku", [dict(v, shop=shop, sku=sku, date_msk=d)
                                             for (sku, d), v in values.items() if sku not in excluded])
        end = lo - timedelta(days=1)
