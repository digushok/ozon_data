"""Скидка Озона: доля, которую платит покупатель, по дням жизни партии (группы SKU), по товару и по магазину.

Доля оплаты = «Оплачено покупателем» / цена продавца (по каждой штуке заказа FBO без отмен);
скидка Озона = 100 − доля. Медиана и 25–75-й перцентили — по штукам.

День 0 — старт партии. Правила по порядку (настройка start_rule: action — все, drop — без правила по акции):
  manual     — задан вручную (настройка launch_dates, ключ «магазин|группа»);
  action     — первый день, когда не меньше половины проданных штук группы прошли с акцией Озона
               (непустой hist_posting_item.actions); если по заказам акций не видно (поле пустое у всех заказов
               группы), — первый день участия SKU группы в акции по снимкам snap_action_product, но только если
               снимки акций уже собирались до первой продажи (иначе неизвестно, когда товар вошёл в акцию);
  drop       — правило «Поставок»: первый день, когда цена продавца стала на promo_drop_pct % (по умолчанию 20 %)
               ниже цены первой продажи — вышли на рабочую цену;
  first_sale — ничего из этого: старт по первой продаже.
Старт ищется только по «основным» SKU группы — начавшим продаваться в первые CORE_DAYS дней партии. SKU, которые
добавили в группу позже (новые цвета), в кривую попадают, но день 0 не сдвигают.
"""
import logging
from datetime import date, timedelta

from . import config, db
from .events import median

log = logging.getLogger("ozondata.discount")

MAX_DAY = 180
CORE_DAYS = 7          # SKU, начавшие продаваться позже первой продажи группы на столько дней, старт не двигают
ACTION_SHARE = 0.5     # доля штук с акцией Озона за день для правила action
RULES = ("action", "drop", "first_sale")


def wquant(pairs, p):
    """Перцентиль по весам: pairs = [(значение, вес)]."""
    pairs = sorted(x for x in pairs if x[1] > 0)
    tot = sum(w for _, w in pairs)
    if not tot:
        return None
    acc = 0
    for v, w in pairs:
        acc += w
        if acc >= p * tot - 1e-9:
            return v
    return pairs[-1][0]


def _agg(items):
    """items: [(q, price, cp)] → показатели."""
    pairs = [(cp / price * 100, q) for q, price, cp in items if price and cp]
    if not pairs:
        return None
    paid = sum(cp * q for q, price, cp in items if price and cp)
    base = sum(price * q for q, price, cp in items if price and cp)
    units = sum(q for q, price, cp in items if price and cp)
    m = wquant(pairs, 0.5)
    mean = paid / base * 100 if base else None
    return {"units": units, "paid_share_median": round(m, 2), "paid_share_p25": round(wquant(pairs, 0.25), 2),
            "paid_share_p75": round(wquant(pairs, 0.75), 2), "paid_share_mean": round(mean, 2),
            "ozon_disc_median": round(100 - m, 2), "ozon_disc_mean": round(100 - mean, 2),
            "seller_price_avg": round(base / units, 2), "buyer_price_avg": round(paid / units, 2)}


def _category(shop):
    """Тип товара по SKU — для сравнения партий одного типа."""
    out = {}
    for r in db.rows("""SELECT p.sku, COALESCE(c.type_name, CAST(p.type_id AS TEXT)) t
                        FROM dim_product p LEFT JOIN dim_category c ON c.type_id = p.type_id
                          AND c.description_category_id = p.description_category_id
                        WHERE p.shop=? AND p.sku IS NOT NULL""", (shop,)):
        out[r["sku"]] = r["t"]
    return out


def core_skus(orders, days=CORE_DAYS):
    """SKU, начавшие продаваться не позже чем через days дней после первой продажи группы."""
    first = {}
    for o in orders:
        first.setdefault(o[2], o[1])
    if not first:
        return set()
    d0 = date.fromisoformat(min(first.values()))
    return {s for s, d in first.items() if (date.fromisoformat(d) - d0).days <= days}


def drop_start(orders, drop_pct):
    """Правило «Поставок»: первый день, когда цена SKU стала на drop_pct % ниже его первой продажи → (день, цена)."""
    first, start, sp = {}, None, None
    for o in orders:
        d, sku, price = o[1], o[2], o[3]
        if not price:
            continue
        if sku not in first:
            first[sku] = price
        elif price <= first[sku] * (1 - drop_pct / 100) + 1e-6 and (start is None or d < start):
            start, sp = d, price
    return start, sp


def action_start(orders, snap_days=None, snap_first=None):
    """Правило action → (день, источник: orders | snapshot) или (None, None).

    orders: [(created_at, date, sku, price, q, actions)] — actions: True (с акцией Озона), False (без), None (неизвестно).
    По заказам: первый день, когда штук с акцией ≥ половины проданных за день. Если ни у одного заказа акции не
    известны — по снимкам: snap_days — дни, когда SKU группы были в акциях; snap_first — первый день, когда
    снимки акций магазина вообще собирались (старт по снимкам — только если он позже начала снимков).
    """
    known = [o for o in orders if o[5] is not None]
    if known:
        day = {}
        for o in known:
            a = day.setdefault(o[1], [0.0, 0.0])
            a[0] += o[4]
            if o[5]:
                a[1] += o[4]
        for d in sorted(day):
            tot, act = day[d]
            if tot and act >= tot * ACTION_SHARE - 1e-9:
                return d, "orders"
    if not any(o[5] for o in known) and snap_days and snap_first:
        first_sale = orders[0][1] if orders else None
        d = min(snap_days)
        if d > snap_first or (first_sale and first_sale >= snap_first):
            return max(d, first_sale) if first_sale else d, "snapshot"
    return None, None


def start_of(orders, drop_pct, manual=None, rule="action", snap_days=None, snap_first=None):
    """orders: [(created_at, date, sku, price[, q, actions])] по времени (заказы основных SKU группы)
    → (дата старта, правило, цена первой, цена старта, старт по акции)."""
    orders = [tuple(o) + (1.0, None)[len(o) - 4:] if len(o) < 6 else tuple(o) for o in orders]
    fp = next((o[3] for o in orders if o[3]), None)
    act = None
    if rule == "action":
        act, _ = action_start(orders, snap_days, snap_first)
    if manual:
        return manual, "manual", fp, None, act
    if act:
        sp = next((o[3] for o in orders if o[1] == act and o[3]), None)
        return act, "action", fp, sp, act
    if rule in ("action", "drop"):
        start, sp = drop_start(orders, drop_pct)
        if start:
            return start, "drop", fp, sp, act
    d0 = orders[0][1] if orders else None
    return d0, "first_sale", fp, None, act


def rebuild(shop):
    cfg = config.settings()
    drop = float(cfg["promo_drop_pct"])
    manual = cfg.get("launch_dates") or {}
    rule = cfg.get("start_rule") or "action"
    snap = {}                     # SKU → дни участия в акциях Озона по снимкам
    for r in db.rows("""SELECT DISTINCT sku, date_msk FROM snap_action_product WHERE shop=? AND sku IS NOT NULL""",
                     (shop,)):
        snap.setdefault(r["sku"], set()).add(r["date_msk"])
    snap_first = db.rows("SELECT MIN(date_msk) d FROM snap_action WHERE shop=?", (shop,))[0]["d"]
    groups = {r["sku"]: r["group_key"] for r in db.rows(
        "SELECT sku, group_key FROM sku_groups WHERE shop=? AND group_key IS NOT NULL", (shop,))}
    rows = db.rows("""SELECT sku, created_at, date_msk, quantity q, price, customer_price cp, actions
                      FROM hist_posting_item
                      WHERE shop=? AND scheme='FBO' AND COALESCE(status,'') NOT LIKE 'cancelled%'
                      AND date_msk IS NOT NULL ORDER BY created_at""", (shop,))
    cats = _category(shop)
    by_group = {}
    for r in rows:
        g = groups.get(r["sku"])
        if g is not None:
            by_group.setdefault(g, []).append(r)
    batches, curve = [], []
    shop_days = {}
    stamp = config.iso(config.now_utc())
    for g, lst in by_group.items():
        orders = [(r["created_at"], r["date_msk"], r["sku"], r["price"], float(r["q"] or 1), _has_action(r["actions"]))
                  for r in lst]
        core = core_skus(orders)
        orders_core = [o for o in orders if o[2] in core]
        snap_days = set().union(*[snap.get(s, set()) for s in core]) if core else set()
        start, how, fp, sp, act = start_of(orders_core, drop, manual.get("%s|%s" % (shop, g)), rule,
                                           snap_days, snap_first)
        if not start:
            continue
        presale = len({r["date_msk"] for r in lst if r["date_msk"] < act}) if act else None
        skus = sorted({r["sku"] for r in lst})
        cat = next((cats.get(s) for s in skus if cats.get(s)), None)
        batches.append({"shop": shop, "group_key": g, "category": cat, "skus": len(skus),
                        "first_sale_date": lst[0]["date_msk"], "first_price": fp, "start_date": start,
                        "start_price": sp, "start_rule": how, "last_date": max(r["date_msk"] for r in lst),
                        "action_start_date": act, "presale_days": presale, "collected_at": stamp})
        d0 = date.fromisoformat(start)
        per_day, per_sku = {}, {}
        for r in lst:
            n = (date.fromisoformat(r["date_msk"]) - d0).days
            if n > MAX_DAY:
                continue
            it = (float(r["q"] or 1), r["price"], r["cp"])
            per_day.setdefault((n, r["date_msk"]), []).append(it)
            per_sku.setdefault((r["sku"], n, r["date_msk"]), []).append(it)
            if n >= 0:
                shop_days.setdefault(n, {}).setdefault(g, []).append(it)
        for (n, d), items in per_day.items():
            a = _agg(items)
            if a:
                curve.append(dict(a, shop=shop, level="group", item=g, group_key=g, day_n=n, date_msk=d,
                                  batches=1, collected_at=stamp))
        for (sku, n, d), items in per_sku.items():
            a = _agg(items)
            if a:
                curve.append(dict(a, shop=shop, level="sku", item=str(sku), group_key=g, day_n=n, date_msk=d,
                                  batches=1, collected_at=stamp))
    for n, gs in shop_days.items():
        a = _agg([it for items in gs.values() for it in items])
        if a:
            curve.append(dict(a, shop=shop, level="shop", item="", group_key=None, day_n=n, date_msk=None,
                              batches=len(gs), collected_at=stamp))
    # последние 2 и 4 недели по магазину — запасной вариант для новой партии без истории
    recent = []
    y = config.now_msk().date() - timedelta(days=1)
    for days in (14, 28):
        a0 = (y - timedelta(days=days - 1)).isoformat()
        a = _agg([(float(r["q"] or 1), r["price"], r["cp"]) for r in rows if a0 <= r["date_msk"] <= y.isoformat()])
        if a:
            recent.append({"shop": shop, "days": days, "date_from": a0, "date_to": y.isoformat(),
                           "units": a["units"], "paid_share_median": a["paid_share_median"],
                           "paid_share_p25": a["paid_share_p25"], "paid_share_p75": a["paid_share_p75"],
                           "ozon_disc_median": a["ozon_disc_median"], "ozon_disc_mean": a["ozon_disc_mean"],
                           "collected_at": stamp})
    # как меняется скидка после событий (по окнам журнала)
    eff = {}
    for r in db.rows("""SELECT type, hours, ozon_disc_change, orders_change_pct FROM event_windows
                        WHERE shop=? AND complete=1 AND ozon_disc_change IS NOT NULL""", (shop,)):
        eff.setdefault((r["type"], r["hours"]), []).append(r)
    effects = []
    for (t, h), lst in eff.items():
        ch = [(x["ozon_disc_change"], 1) for x in lst]
        oc = [x["orders_change_pct"] for x in lst if x["orders_change_pct"] is not None]
        effects.append({"shop": shop, "type": t, "hours": h, "events": len(lst),
                        "disc_change_median": round(wquant(ch, 0.5), 2), "disc_change_p25": round(wquant(ch, 0.25), 2),
                        "disc_change_p75": round(wquant(ch, 0.75), 2),
                        "orders_change_median": round(median(oc), 1) if oc else None, "collected_at": stamp})
    c = db.connect()
    c.execute("BEGIN IMMEDIATE")
    try:
        for t in ("discount_batch", "discount_curve", "discount_recent", "discount_event_effect"):
            c.execute("DELETE FROM %s WHERE shop=?" % t, (shop,))
        c.execute("COMMIT")
    except Exception:
        c.execute("ROLLBACK")
        raise
    db.upsert("discount_batch", batches)
    for i in range(0, len(curve), 5000):
        db.upsert("discount_curve", curve[i:i + 5000])
    db.upsert("discount_recent", recent)
    db.upsert("discount_event_effect", effects)
    log.info("%s: скидка Озона — партий %d, точек кривой %d", shop, len(batches), len(curve))
    return len(batches)


def _has_action(v):
    """hist_posting_item.actions → True (есть акции), False (пусто). Поле заполняется сборщиком всегда:
    пустой список хранится как NULL, поэтому «неизвестно» отличить нельзя — пусто значит «без акций»."""
    if v in (None, "", "[]", "null"):
        return False
    return True


def view(b):
    """Для вкладки «Скидка»: партии, кривая выбранной группы, прошлые партии того же типа, среднее по магазину."""
    shop = b["shop"]
    batches = db.rows("SELECT * FROM discount_batch WHERE shop=? ORDER BY start_date DESC", (shop,))
    g = b.get("group") or (batches[0]["group_key"] if batches else None)
    out = {"batches": batches, "group": g, "recent": db.rows("SELECT * FROM discount_recent WHERE shop=? ORDER BY days",
                                                              (shop,)),
           "effects": db.rows("SELECT * FROM discount_event_effect WHERE shop=? ORDER BY type, hours", (shop,)),
           "shop_curve": db.rows("""SELECT day_n, units, paid_share_median, paid_share_p25, paid_share_p75,
                                           ozon_disc_median, ozon_disc_mean, batches FROM discount_curve
                                    WHERE shop=? AND level='shop' ORDER BY day_n""", (shop,)),
           "settings": {k: config.settings()[k] for k in ("promo_drop_pct", "launch_dates", "start_rule")}}
    if g is None:
        return out
    cur = next((x for x in batches if x["group_key"] == g), None)
    out["curve"] = db.rows("""SELECT day_n, date_msk, units, paid_share_median, paid_share_p25, paid_share_p75,
                                     ozon_disc_median, ozon_disc_mean, seller_price_avg, buyer_price_avg
                              FROM discount_curve WHERE shop=? AND level='group' AND item=? ORDER BY day_n""", (shop, g))
    out["skus"] = db.rows("""SELECT item sku, day_n, units, ozon_disc_median FROM discount_curve
                             WHERE shop=? AND level='sku' AND group_key=? ORDER BY item, day_n""", (shop, g))
    past = [x for x in batches if x["group_key"] != g and cur and x["category"] == cur["category"]
            and x["start_date"] < (cur["start_date"] or "")][:5]
    out["past"] = []
    for x in past:
        out["past"].append({"group_key": x["group_key"], "start_date": x["start_date"], "curve": db.rows(
            """SELECT day_n, units, ozon_disc_median FROM discount_curve WHERE shop=? AND level='group' AND item=?
               ORDER BY day_n""", (shop, x["group_key"]))})
    return out


def set_launch(shop, group, day):
    s = config.settings()
    ld = dict(s.get("launch_dates") or {})
    k = "%s|%s" % (shop, group)
    if day:
        date.fromisoformat(day[:10])
        ld[k] = day[:10]
    else:
        ld.pop(k, None)
    config.save_settings({"launch_dates": ld})
    rebuild(shop)
