"""Финансы: разбивка начислений Озона по статьям, себестоимость, НДС и налог, чистая прибыль.

Деньги считаются от итога каждого начисления (hist_accrual, line=total) — это то, что Озон зачислил или списал.
Разбивка на статьи (продажи, комиссия, логистика, баллы, хранение, реклама, прочее) — по строкам начисления;
что не разложилось по строкам, попадает в «прочее», так что статьи всегда складываются в итог.

Дата — дата начисления (продажа засчитывается, когда Озон её начислил, обычно после доставки), а не дата заказа.

Налог — по настройке магазина (shops.json, «Настройки → Налоги»):
  mode: none — не считать; income — % от выручки (УСН «доходы»); profit — % от прибыли (УСН «доходы минус
  расходы», с минимальным налогом min_rate % от выручки); vat — ставка НДС, % (выделяется из выручки);
  base: all — выручка для налога вместе с баллами Озона, paid — без баллов за скидки (письмо ФНС от 02.09.2026
  № СД-35-3/11693@: доход — цена со скидкой, баллы не доход). На саму прибыль до налога base не влияет.

Ставки налога бывают с датой «действует с» (tax.periods): день считается по тем, что действовали в этот день.
"""
import logging
import re
from collections import OrderedDict, defaultdict
from datetime import date, timedelta
from itertools import groupby
import threading

from . import config, db, lots, shops

log = logging.getLogger("ozondata.finance")

GROUP_RX = re.compile(r"^\s*\d+\s*(микро|сд|sd|юсб|usb)(?![а-яёa-z])", re.I)
KIND_RX = re.compile(r"^\W*(карт\w*\s+(расширения\s+)?памяти|micro\s?sd|(usb[\s-]*)?(флеш|flash)|usb[\s-]*накопител)", re.I)
PRICE_KINDS = ("seller_price", "sale_price", "sale_amount")
MART_COLUMNS = ("fin_revenue", "fin_qty", "fin_commission", "fin_logistics", "fin_services", "fin_payout", "cogs",
                "cogs_missing_qty", "fin_returned_qty", "disposed_qty", "cogs_returns", "cogs_disposed", "vat", "tax",
                "profit", "profit_margin", "fin_points", "fin_partner")
BUCKET_TITLES = [
    ("revenue", "Продажи минус возвраты (оплатил покупатель + баллы и партнёрские программы от Озона)"),
    ("commission", "Комиссия Озона"),
    ("logistics", "Логистика и доставка"),
    ("bonus", "Баллы, соинвестирование, партнёрские программы"),
    ("storage", "Хранение и размещение"),
    ("ads", "Реклама и продвижение (списано Озоном)"),
    ("disposal", "Утилизация (плата Озону)"),
    ("services", "Прочие услуги Озона"),
]
TAX_DEFAULT = {"mode": "none", "rate": 6.0, "min_rate": 1.0, "vat": 0.0, "base": "all"}
TAX_MODES = {"none": "не считать", "income": "% от выручки (УСН «доходы»)",
             "profit": "% от прибыли (УСН «доходы минус расходы»)"}


def tax_periods(shop_code):
    """[(с какого дня, настройки)] по порядку; первые — с "" (с самого начала)."""
    base = dict(TAX_DEFAULT)
    base.update((shops.get(shop_code) or {}).get("tax") or {})
    later = base.pop("periods", None) or []
    return [("", base)] + [(p["from"], dict(TAX_DEFAULT, **{k: v for k, v in p.items() if k != "from"}))
                           for p in sorted(later, key=lambda p: p["from"])]


def tax_at(periods, day):
    return next(t for since, t in reversed(periods) if since <= day)


def tax_spans(periods, date_from, date_to):
    """Период отчёта по кускам с одними ставками: [(с, по, настройки)]."""
    out = []
    for i, (since, t) in enumerate(periods):
        lo = max(since, date_from)
        hi = date_to
        if i + 1 < len(periods):
            hi = min(hi, (date.fromisoformat(periods[i + 1][0]) - timedelta(days=1)).isoformat())
        if lo <= hi:
            out.append((lo, hi, t))
    return out


def taxable(revenue, points, tax):
    """Выручка, с которой считаются НДС и УСН."""
    return revenue - points if tax.get("base") == "paid" else revenue


def types():
    return {r["type_id"]: r for r in db.rows("SELECT * FROM dim_accrual_type")}


def _bucket(tp, type_id, fallback):
    from .collectors.finance import bucket_of
    t = tp.get(type_id)
    if t:      # по названию заново: в старых базах bucket записан по английскому коду и весь ушёл в «прочее»
        return bucket_of(t.get("name"), t.get("description"))
    return fallback


def decompose(lines, tp):
    """Строки одного начисления → [(sku|None, статья, сумма)], штуки по SKU (со знаком: возврат — минус),
    баллы за скидки по SKU (они уже внутри продаж — нужны отдельно только для налога)."""
    total = next((l["amount"] for l in lines if l["kind"] == "total"), 0.0) or 0.0
    parts, qty, points = [], {}, {}
    prod = defaultdict(dict)
    svc = defaultdict(float)
    for l in lines:
        k = l["kind"]
        if k in ("seller_price", "sale_price", "sale_amount", "sale_commission", "commission", "bonus",
                 "coinvestment", "delivery_total"):
            prod[l["sku"]][k] = (prod[l["sku"]].get(k) or 0) + (l["amount"] or 0)
            if k in PRICE_KINDS:       # у строки доставки того же товара количество бывает другим
                prod[l["sku"]].setdefault("_q", abs(l["quantity"] or 0))
        elif k == "delivery_service":
            svc[l["sku"]] += l["amount"] or 0
            prod[l["sku"]]          # товар только с доставкой, без цены — тоже строка
        elif k == "item_fee":
            parts.append((l["sku"], _bucket(tp, l["type_id"], "services"), l["amount"] or 0))
        elif k in ("non_item_fee", "container_fee"):
            parts.append((None, _bucket(tp, l["type_id"], "logistics" if k == "container_fee" else "services"),
                          l["amount"] or 0))
    weights, revs = {}, {}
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
        revs[sku] = rev
        points[sku] = (p.get("bonus") or 0) if "sale_price" in p else 0
        parts += [(sku, "commission", com), (sku, "logistics", log_)]
        # штуки — только у продажи/возврата (есть цена товара). Отдельное начисление за логистику
        # (доставка, обратная логистика, приём возврата) тоже несёт quantity, но товар не продан и не возвращён —
        # раньше по знаку итога (минус) оно считалось возвратом и давало себестоимость с плюсом.
        price = next((p[k] for k in ("seller_price", "sale_amount", "sale_price") if p.get(k)), 0)
        qty[sku] = (p.get("_q") or 0) * (1 if price > 0 else -1) if price else 0
    rest = total - sum(a for _, _, a in parts) - sum(revs.values())
    # Несколько штук в отправлении: цена и баллы могут прийти за одну штуку. Верим итогу начисления: если с ценой
    # «за штуку × количество» он сходится до копейки, а без умножения нет, значит цена за штуку.
    if abs(rest) >= 0.01:
        many = {s: prod[s].get("_q") or 1 for s in revs if "sale_price" in prod[s]}
        extra = sum(revs[s] * (n - 1) for s, n in many.items())
        if abs(extra) >= 0.01 and abs(rest - extra) < 0.015:
            for s, n in many.items():
                revs[s] *= n
                points[s] *= n
            rest -= extra
    parts += [(s, "revenue", v) for s, v in revs.items()]
    weights = {s: abs(v) for s, v in revs.items()}
    rest = round(rest, 2)
    if abs(rest) >= 0.01:
        skus = [s for s in weights] or sorted({s for s, _, _ in parts if s is not None}, key=str)
        if skus:
            w = sum(weights.get(s, 0) for s in skus)
            for s in skus:
                share = weights.get(s, 0) / w if w else 1 / len(skus)
                parts.append((s, "services", rest * share))
        else:
            parts.append((None, "services", rest))
    return parts, qty, points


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
                parts, _, points = decompose(lines,tp)
                amounts["_points"] += sum(points.values())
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
        parts, qty, points = decompose(lines, tp)
        for sku, b, a in parts:
            if sku is not None:
                out[(sku, d)][b] += a
        for sku, q in qty.items():
            if sku is not None:
                out[(sku, d)]["qty"] += q
                out[(sku, d)]["returned"] += max(-q, 0)
        for sku, v in points.items():
            if sku is not None:
                out[(sku, d)]["points"] += v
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


def return_is_loss(shop):
    """SKU карт памяти и флешек: возвращённую штуку владелец считает потерянной, себестоимость назад не прибавляется.

    Вид — по типу товара Озона, группе («12микро», «8сд», «10юсб»), а если типа нет — по началу названия:
    «видеоняня с картой памяти» и «повербанк 2 USB» сюда попадать не должны."""
    out = set()
    for r in db.rows("""SELECT s.sku, p.name, c.type_name, g.group_key FROM (
                          SELECT sku FROM dim_sku WHERE shop=? UNION SELECT sku FROM sku_groups WHERE shop=?) s
                        LEFT JOIN dim_sku k ON k.shop=? AND k.sku=s.sku
                        LEFT JOIN dim_product p ON p.shop=k.shop AND p.product_id=k.product_id
                        LEFT JOIN dim_category c ON c.type_id=p.type_id
                                                AND c.description_category_id=p.description_category_id
                        LEFT JOIN sku_groups g ON g.shop=? AND g.sku=s.sku""", (shop,) * 4):
        if GROUP_RX.search(r["group_key"] or "") or KIND_RX.search(r["type_name"] or r["name"] or r["group_key"] or ""):
            out.add(r["sku"])
    return out


def disposed(shop, date_from, date_to, lossy):
    """Списанное по дням: ({(sku, дата): штук}, {(sku, дата): штук, чью себестоимость ещё надо вычесть}).

    Штука, списанная со склада или после отмены, нигде не вычтена — вычитаем. Списанный возврат: у обычного товара
    возврат вернул себестоимость в прибыль, поэтому тоже вычитаем; у карт и флешек (lossy) она осталась вычтенной при
    продаже — второй раз нельзя. Так же, если продажа начислена, а возврата денег не было."""
    window = db.rows("""SELECT row_key, date_msk, sku, posting_number, quantity FROM hist_disposal
                        WHERE shop=? AND date_msk BETWEEN ? AND ?""", (shop, date_from, date_to))
    qty, cost = defaultdict(float), defaultdict(float)
    postings = set()
    for r in window:
        qty[(r["sku"], r["date_msk"])] += r["quantity"] or 0
        if r["posting_number"]:
            postings.add(r["posting_number"])
        else:
            cost[(r["sku"], r["date_msk"])] += r["quantity"] or 0
    charged, rows = defaultdict(float), []
    postings = sorted(postings)
    for i in range(0, len(postings), 500):
        part = postings[i:i + 500]
        marks = ",".join("?" * len(part))
        for a in db.rows("""SELECT unit_number, sku, MAX(ABS(COALESCE(quantity, 0))) q, MAX(amount) hi, MIN(amount) lo
                            FROM hist_accrual WHERE shop=? AND unit_number IN (%s) AND amount<>0
                              AND kind IN ('seller_price', 'sale_price', 'sale_amount')
                            GROUP BY unit_number, sku, accrual_id""" % marks, [shop] + part):
            if a["hi"] > 0:
                charged[(a["unit_number"], a["sku"])] += a["q"]
            elif a["sku"] not in lossy:
                charged[(a["unit_number"], a["sku"])] -= a["q"]
        # списания этих отправлений за всё время: иначе вторая часть решалась бы без первой
        rows += db.rows("""SELECT row_key, date_msk, sku, posting_number, quantity FROM hist_disposal
                           WHERE shop=? AND posting_number IN (%s)""" % marks, [shop] + part)
    for r in sorted(rows, key=lambda r: (r["date_msk"], r["row_key"])):
        k, q = (r["posting_number"], r["sku"]), r["quantity"] or 0
        covered = min(max(charged[k], 0), q)
        charged[k] -= covered
        if q > covered and date_from <= r["date_msk"] <= date_to:
            cost[(r["sku"], r["date_msk"])] += q - covered
    return dict(qty), dict(cost)


def _cabinet_from(shop):
    """С какого дня есть расход по товарам из рекламного кабинета (None — кабинет не собирался)."""
    return db.rows("""SELECT MIN(d) d FROM (
                        SELECT MIN(date_msk) d FROM hist_ad_sku_day WHERE shop=? AND expense>0
                        UNION ALL SELECT MIN(date_msk) FROM hist_ad_cpo_order WHERE shop=? AND expense>0)""",
                   (shop, shop))[0]["d"]


def clear_stale(shop, date_from, date_to, values):
    """Озон убрал начисление при повторной загрузке дня — старая прибыль товара за этот день не остаётся в витрине."""
    old = [(shop, r["sku"], r["date_msk"]) for r in db.rows(
        """SELECT sku, date_msk FROM mart_daily_sku WHERE shop=? AND date_msk BETWEEN ? AND ?
           AND fin_payout IS NOT NULL""", (shop, date_from, date_to)) if (r["sku"], r["date_msk"]) not in values]
    if old:
        c = db.connect()
        with db.transaction(c):
            c.executemany("UPDATE mart_daily_sku SET %s WHERE shop=? AND sku=? AND date_msk=?"
                          % ", ".join(k + "=NULL" for k in MART_COLUMNS), old)


def lot_costs(shop, date_to, base, lossy):
    """Себестоимость по очереди поставок: (sku, день) → (всего, возвраты-потери, списанное) или None — цена неизвестна.
    Только товары с ценой в поставке и дни с начала их очереди; очередь всегда считается с этого начала."""
    queues = lots.lots(shop, base)
    queues = {s: v for s, v in queues.items() if v[0] <= date_to}
    if not queues:
        return {}, {}
    start = min(v[0] for v in queues.values())
    tp = types()
    moves = defaultdict(lambda: [0.0, 0.0, 0.0])          # продано, вернули, списано
    skus = sorted(queues)
    rows = db.rows("""SELECT accrual_id, date_msk, sku, quantity, kind, type_id, amount FROM hist_accrual
                      WHERE shop=? AND sku IN (%s) AND date_msk BETWEEN ? AND ? ORDER BY date_msk, accrual_id, rowid"""
                   % ",".join("?" * len(skus)), (shop, *skus, start, date_to))
    for _, lines in groupby(rows, key=lambda r: (r["date_msk"], r["accrual_id"])):
        lines = list(lines)
        for sku, q in decompose(lines, tp)[1].items():
            moves[(sku, lines[0]["date_msk"])][0 if q > 0 else 1] += abs(q)
    for (sku, d), q in disposed(shop, start, date_to, lossy)[1].items():
        if sku in queues:
            moves[(sku, d)][2] += q
    out = {}
    for sku, (since, queue) in queues.items():
        days = [(d, *moves[(s, d)]) for s, d in sorted(k for k in moves if k[0] == sku and k[1] >= since)]
        for d, value in lots.walk(queue, days, sku in lossy).items():
            out[(sku, d)] = value
    return out, {s: v[0] for s, v in queues.items()}


def mart_values(shop, date_from, date_to, ads_by_key):
    """Колонки финансов для mart_daily_sku. ads_by_key: (sku, дата) → расход на рекламу (рекламный кабинет).

    День, когда по товару была только реклама, без начислений, тоже попадает в прибыль (минусом). Но только если
    начисления за этот день загружены: иначе у сегодняшнего дня был бы один расход без продаж.
    Пока рекламный кабинет не собирался, реклама по товару берётся из начислений."""
    days = sku_days(shop, date_from, date_to)
    loaded = {r["date_msk"] for r in db.rows(
        "SELECT date_msk FROM fin_days WHERE shop=? AND date_msk BETWEEN ? AND ?", (shop, date_from, date_to))}
    lossy = return_is_loss(shop)
    gone, gone_cost = disposed(shop, date_from, date_to, lossy)
    for k in [k for k, v in ads_by_key.items() if v] + list(gone):
        if k[1] in loaded:
            days[k]          # строка с нулями по всем статьям
    if not days:
        return {}
    cost = costs(shop)
    periods = tax_periods(shop)
    cabinet_from = _cabinet_from(shop)
    by_lot, lot_from = lot_costs(shop, date_to, cost, lossy)
    out = {}
    for (sku, d), b in days.items():
        rev = b["revenue"]
        t = tax_at(periods, d)
        vat_k = t["vat"] / (100 + t["vat"]) if t["vat"] else 0
        base = taxable(rev, b["points"], t)
        payout = sum(v for k, v in b.items() if k not in ("qty", "returned", "ads", "points"))   # реклама — из рекламного кабинета
        q = b["qty"]
        c = cost.get(sku)
        kept = b["returned"] if sku in lossy else 0          # возврат карты или флешки — потеря, а не товар обратно
        lost = gone_cost.get((sku, d), 0)
        units = q + kept + lost
        cogs = units * c if c is not None else 0.0
        back_cost, gone_money = kept * (c or 0), lost * (c or 0)
        known = c is not None
        if sku in lot_from and d >= lot_from[sku]:
            value = by_lot.get((sku, d), (0.0, 0.0, 0.0))
            known = value is not None
            cogs, back_cost, gone_money = value or (0.0, 0.0, 0.0)
        ads = ads_by_key.get((sku, d)) or 0.0
        if not ads and (cabinet_from is None or d < cabinet_from):
            ads = -b["ads"]
        vat = base * vat_k
        if t["mode"] == "income":
            tax = (base - vat) * t["rate"] / 100
        elif t["mode"] == "profit":
            tax = (payout - cogs - ads - vat) * t["rate"] / 100
        else:
            tax = 0.0
        out[(sku, d)] = {
            "fin_revenue": round(rev, 2), "fin_qty": round(q, 2), "fin_commission": round(b["commission"], 2),
            "fin_logistics": round(b["logistics"], 2),
            "fin_services": round(b["bonus"] + b["storage"] + b["disposal"] + b["services"], 2), "fin_payout": round(payout, 2),
            "cogs": round(cogs, 2), "cogs_missing_qty": round(units, 2) if not known and units else 0,
            "fin_returned_qty": round(b["returned"], 2), "disposed_qty": round(gone.get((sku, d), 0), 2),
            "cogs_returns": round(back_cost, 2), "cogs_disposed": round(gone_money, 2),
            "vat": round(vat, 2), "tax": round(tax, 2), "profit": round(payout - cogs - ads - vat - tax, 2)}
        out[(sku, d)]["profit_margin"] = round(out[(sku, d)]["profit"] / rev * 100, 2) if rev else None
    return out


def _sums(shop, date_from, date_to):
    with _summary_lock:
        return _totals(shop, date_from, date_to, types())


def summary(shop, date_from, date_to, prepared=None, sums=None):
    """Отчёт о прибыли магазина за период (по датам начислений).

    Если внутри периода менялись налоговые ставки, каждый кусок считается по своим, затем куски складываются;
    sums(с, по) — готовые суммы начислений за кусок."""
    b = prepared
    if b is None:
        b = _sums(shop, date_from, date_to)
    ads_in_acc = abs(b["ads"]) >= 0.01             # по всему периоду: иначе рекламу кабинета добавило бы куску без неё
    spans = tax_spans(tax_periods(shop), date_from, date_to)
    if len(spans) < 2:
        t = spans[0][2] if spans else tax_periods(shop)[-1][1]
        return _span(shop, date_from, date_to, b, t, ads_in_acc)
    parts = [_span(shop, lo, hi, (sums or (lambda x, y: _sums(shop, x, y)))(lo, hi), t, ads_in_acc)
             for lo, hi, t in spans]
    out = dict(parts[-1], **{"from": date_from, "to": date_to})
    for k in ("payout", "no_sku", "perf_ads", "cabinet_ads", "points", "tax_base", "qty", "cogs", "cogs_missing_qty",
              "cogs_returns", "cogs_disposed", "disposed_qty", "vat", "tax", "profit_before_tax", "net"):
        out[k] = round(sum(p[k] for p in parts), 2)
    out["lines"] = [dict(line, amount=round(sum(p["lines"][i]["amount"] for p in parts), 2))
                    for i, line in enumerate(parts[0]["lines"])]
    out["cogs_missing_skus"] = sorted({s for p in parts for s in p["cogs_missing_skus"]})
    rev = out["lines"][0]["amount"]
    out["margin"] = round(out["net"] / rev * 100, 2) if rev else None
    out["taxes"] = [{"from": lo, "to": hi, "settings": t} for lo, hi, t in spans]
    return out


def _span(shop, date_from, date_to, b, t, ads_in_acc):
    total, no_sku = b["_total"], b["_no_sku"]
    m = db.rows("""SELECT SUM(cogs) cogs, SUM(cogs_missing_qty) miss, SUM(fin_qty) q,
                          SUM(cogs_returns) back, SUM(cogs_disposed) gone, SUM(disposed_qty) gone_q
                   FROM mart_daily_sku WHERE shop=? AND date_msk BETWEEN ? AND ?""", (shop, date_from, date_to))[0]
    # расход из рекламного кабинета — только за дни с загруженными начислениями, иначе реклама есть, а продаж ещё нет
    cabinet = db.rows("""SELECT SUM(ads_expense) ads FROM mart_daily_sku WHERE shop=? AND date_msk BETWEEN ? AND ?
                         AND date_msk IN (SELECT date_msk FROM fin_days WHERE shop=?)""",
                      (shop, date_from, date_to, shop))[0]["ads"] or 0.0
    # Товары (SKU), у которых за период продано без себестоимости: «не задана у 3 510 шт» читалось как 3 510 товаров.
    miss_skus = [r["sku"] for r in db.rows("""SELECT sku FROM mart_daily_sku WHERE shop=? AND date_msk BETWEEN ? AND ?
                                               GROUP BY sku HAVING SUM(cogs_missing_qty) > 0 ORDER BY sku""",
                                            (shop, date_from, date_to))]
    perf_ads = 0.0 if ads_in_acc else cabinet
    cogs = m["cogs"] or 0.0
    rev = b["revenue"]
    base = taxable(rev, b["_points"], t)
    vat = base * t["vat"] / (100 + t["vat"]) if t["vat"] else 0.0
    pbt = total - perf_ads - cogs - vat
    if t["mode"] == "income":
        tax = (base - vat) * t["rate"] / 100
    elif t["mode"] == "profit":
        tax = max(max(pbt, 0) * t["rate"] / 100, (base - vat) * t["min_rate"] / 100)
    else:
        tax = 0.0
    net = pbt - tax
    rows = [{"key": k, "title": title, "amount": round(b[k], 2)} for k, title in BUCKET_TITLES]
    return {"shop": shop, "from": date_from, "to": date_to, "lines": rows, "payout": round(total, 2),
            "no_sku": round(no_sku, 2), "ads_in_accruals": ads_in_acc, "perf_ads": round(perf_ads, 2),
            "cabinet_ads": round(cabinet, 2), "points": round(b["_points"], 2), "tax_base": round(base, 2),
            "qty": round(m["q"] or 0, 2), "cogs": round(cogs, 2), "cogs_missing_qty": round(m["miss"] or 0, 2),
            "cogs_missing_skus": miss_skus, "cogs_returns": round(m["back"] or 0, 2),
            "cogs_disposed": round(m["gone"] or 0, 2), "disposed_qty": round(m["gone_q"] or 0, 2),
            "vat": round(vat, 2), "tax": round(tax, 2), "profit_before_tax": round(pbt, 2), "net": round(net, 2),
            "margin": round(net / rev * 100, 2) if rev else None, "tax_settings": t, "taxes": [],
            "loaded_from": (db.rows("SELECT MIN(date_msk) d FROM fin_days WHERE shop=?", (shop,))[0]["d"]),
            "loaded_to": (db.rows("SELECT MAX(date_msk) d FROM fin_days WHERE shop=?", (shop,))[0]["d"])}


def by_items(shop, date_from, date_to, level="group"):
    col = "COALESCE(group_key, 'без группы')" if level == "group" else "sku"
    rows = db.rows("""SELECT %s AS item, MAX(offer_id) offer_id, MAX(name) name, COUNT(DISTINCT sku) skus,
                             SUM(fin_qty) qty, SUM(fin_revenue) revenue, SUM(fin_commission) commission,
                             SUM(fin_logistics) logistics, SUM(fin_services) services, SUM(fin_payout) payout,
                             SUM(fin_payout) - SUM(cogs) - SUM(vat) - SUM(tax) - SUM(profit) ads, SUM(cogs) cogs, SUM(cogs_missing_qty) miss, SUM(vat) vat,
                             SUM(fin_returned_qty) returned, SUM(disposed_qty) disposed,
                             SUM(cogs_returns) cogs_returns, SUM(cogs_disposed) cogs_disposed,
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


def outside(s, items):
    """Что в чистой прибыли магазина не относится к товарам: строки таблицы + это = итог отчёта."""
    total = lambda k: sum(r[k] or 0 for r in items)  # noqa: E731
    in_acc = sum(l["amount"] for l in s["lines"] if l["key"] == "ads")
    fees = s["payout"] - in_acc - total("payout")                     # подписки, услуги и сборы по магазину
    ads = in_acc - s["perf_ads"] + total("ads")                       # реклама, не попавшая в строки товаров
    tax = total("vat") + total("tax") - s["vat"] - s["tax"]           # минимальный налог, расходы магазина в базе
    return {"fees": round(fees, 2), "ads": round(ads, 2), "tax": round(tax, 2),
            "profit": round(s["net"] - total("profit"), 2)}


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
            clear_stale(*bounds, values)
            if any(k not in ads and k[0] not in excluded for k in values):
                mart.rebuild(*bounds)  # пропуск после прерванной загрузки
            else:
                db.upsert("mart_daily_sku", [dict(v, shop=shop, sku=sku, date_msk=d)
                                             for (sku, d), v in values.items() if sku not in excluded])
        end = lo - timedelta(days=1)
