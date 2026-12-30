"""Заявки на поставку FBO — что едет и сколько обычно едет (для «Планирования» в программе «Поставки»).

mart_supply_eta  — по SKU и кластеру: сколько штук в незакрытых заявках и когда ожидается (дата таймслота).
supply_lead_time — фактический срок поставки по кластерам: медиана дней от создания заявки до приёмки на складе
                   (по заявкам, принятым за последние LEAD_DAYS дней) и медиана дней от начала приёмки до продажи.
supply_arrival   — по поставке и SKU: когда началась «приёмка на складе» и когда доступный остаток на складе
                   назначения вырос на привезённое (снимки snap_stock_cluster + продажи с этого склада).
Пересчитывается после каждого сбора заявок (collectors/supply.py) и после любого сбора (runner.derived).
"""
from datetime import date, datetime, timedelta

from . import config, db
from .discount import wquant, wquants
from .perfreport import ru_date

LEAD_DAYS = 60
NOT_ARRIVED = ("CANCELLED", "REJECTED_AT_SUPPLY_WAREHOUSE", "OVERDUE")
LATER = ["REPORTS_CONFIRMATION_AWAITING", "REPORT_REJECTED", "COMPLETED"]
STAGE = {"DATA_FILLING": "в заявке", "READY_TO_SUPPLY": "в заявке",
         "ACCEPTED_AT_SUPPLY_WAREHOUSE": "в пути", "IN_TRANSIT": "в пути",
         "ACCEPTANCE_AT_STORAGE_WAREHOUSE": "приёмка"}


def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def rebuild(shop):
    stamp = config.iso(config.now_utc())
    eta = {}
    for r in db.rows("""SELECT o.order_id, o.state, o.cluster_id, o.cluster_name, o.eta_date, i.sku, i.offer_id,
                               i.qty_declared FROM hist_supply_order o
                        JOIN hist_supply_order_item i ON i.shop=o.shop AND i.order_id=o.order_id
                                                     AND i.supply_id=o.supply_id
                        WHERE o.shop=? AND o.state IN (%s)""" % ",".join("?" * len(STAGE)), [shop] + list(STAGE)):
        k = (r["sku"], r["cluster_id"], r["eta_date"], STAGE[r["state"]])
        x = eta.setdefault(k, {"shop": shop, "sku": r["sku"], "offer_id": r["offer_id"], "cluster_id": r["cluster_id"],
                               "cluster_name": r["cluster_name"], "eta_date": r["eta_date"], "stage": k[3],
                               "qty": 0, "orders": set(), "computed_at": stamp})
        x["qty"] += r["qty_declared"] or 0
        x["orders"].add(r["order_id"])
    eta_rows = [dict(x, orders=len(x["orders"]), order_ids=",".join(str(i) for i in sorted(x["orders"])))
                for x in eta.values()]
    since = (config.now_msk().date() - timedelta(days=LEAD_DAYS)).isoformat()
    by = {}
    for r in db.rows("""SELECT order_id, cluster_id, MAX(cluster_name) cluster_name, MIN(created_at) created_at,
                               MIN(accepted_at) accepted_at
                        FROM hist_supply_order WHERE shop=? AND accepted_date >= ? AND state NOT IN ('CANCELLED',
                        'REJECTED_AT_SUPPLY_WAREHOUSE') GROUP BY order_id, cluster_id""", (shop, since)):
        a, b = _ts(r["created_at"]), _ts(r["accepted_at"])
        if a and b and b >= a:
            by.setdefault((r["cluster_id"], r["cluster_name"]), []).append(round((b - a).total_seconds() / 86400, 1))
    lead = []
    for (cid, name), days in by.items():
        pairs = [(d, 1) for d in days]
        p25, median, p75 = wquants(pairs, (0.25, 0.5, 0.75))
        lead.append({"shop": shop, "cluster_id": cid, "cluster_name": name, "orders": len(days),
                     "median_days": median, "p25_days": p25, "p75_days": p75,
                     "min_days": min(days), "max_days": max(days), "window_from": since,
                     "window_to": config.now_msk().date().isoformat(), "computed_at": stamp})
    arrival = arrivals(shop, stamp)
    stock = {}
    for a in arrival:
        if a["days_to_stock"] is not None and (a["acceptance_started_date"] or "") >= since:
            stock.setdefault(a["cluster_id"], {})[(a["order_id"], a["supply_id"])] = \
                max(a["days_to_stock"], stock.get(a["cluster_id"], {}).get((a["order_id"], a["supply_id"]), 0))
    byc = {x["cluster_id"]: x for x in lead}
    names = {a["cluster_id"]: a["cluster_name"] for a in arrival}
    for cid, per in stock.items():
        days = list(per.values())          # по поставке — самый поздний SKU
        x = byc.get(cid)
        if x is None:
            x = byc[cid] = {"shop": shop, "cluster_id": cid, "cluster_name": names.get(cid), "orders": 0,
                            "window_from": since, "window_to": config.now_msk().date().isoformat(),
                            "computed_at": stamp}
            lead.append(x)
        x.update(stock_supplies=len(days), stock_median_days=wquant([(d, 1) for d in days], 0.5),
                 stock_max_days=max(days))
    c = db.connect()
    with db.transaction(c):
        c.execute("DELETE FROM supply_arrival WHERE shop=?", (shop,))
        db.upsert("supply_arrival", arrival)
        c.execute("DELETE FROM mart_supply_eta WHERE shop=?", (shop,))
        c.execute("DELETE FROM supply_lead_time WHERE shop=?", (shop,))
        db.upsert("mart_supply_eta", eta_rows)
        db.upsert("supply_lead_time", lead)
    return len(eta_rows)


def _acceptance_start(shop):
    """order_id → (момент начала приёмки, источник)."""
    out = {}
    for r in db.rows("SELECT order_id, state, state_updated_at, seen_at FROM hist_supply_order_state WHERE shop=?",
                     (shop,)):
        if r["state"] == "ACCEPTANCE_AT_STORAGE_WAREHOUSE":
            out[r["order_id"]] = (r["state_updated_at"], "ozon_state_time") if r["state_updated_at"] \
                else (r["seen_at"], "first_seen")
    for r in db.rows("""SELECT order_id, MIN(COALESCE(state_updated_at, seen_at)) at FROM hist_supply_order_state
                        WHERE shop=? AND state IN (%s) GROUP BY order_id""" % ",".join("?" * len(LATER)),
                     [shop] + LATER):
        if r["order_id"] not in out and r["at"]:
            out[r["order_id"]] = (r["at"], "later_state")
    return out


def _sold_at(shop, whs, sku, since, times):
    """Накопительные продажи к каждому снимку за один проход по заказам."""
    if not times or not whs:
        return {}
    cutoffs = sorted(set(times))
    sales = db.stream("""SELECT COALESCE(p.in_process_at, p.created_at) at_time, i.quantity q
                         FROM hist_posting_item i JOIN hist_posting p
                           ON p.shop=i.shop AND p.posting_number=i.posting_number
                         WHERE i.shop=? AND i.sku=? AND p.warehouse_id IN (%s)
                           AND COALESCE(p.status,'')<>'cancelled'
                           AND COALESCE(p.in_process_at, p.created_at)>?
                           AND COALESCE(p.in_process_at, p.created_at)<=?
                         ORDER BY at_time""" % ",".join("?" * len(whs)),
                      [shop, sku] + list(whs) + [since, cutoffs[-1]])
    row = next(sales, None)
    out, qty = {}, 0
    for t in cutoffs:
        while row is not None and row["at_time"] <= t:
            qty += row["q"] or 0
            row = next(sales, None)
        out[t] = int(qty)
    return out


def _cluster_warehouses(shop):
    """Кластер размещения (ID из заявок) → склады остатков. Справочник dim_cluster (/v1/cluster/list): его склады,
    склады снимка с тем же ID кластера или названием; без справочника — склады снимка с тем же ID."""
    snap = db.rows("SELECT DISTINCT cluster_id, cluster_name, warehouse_id FROM snap_stock_cluster WHERE shop=? "
                   "AND warehouse_id IS NOT NULL AND warehouse_id <> 0", (shop,))
    out = {}
    for r in snap:
        out.setdefault(r["cluster_id"], set()).add(r["warehouse_id"])
    for d in db.rows("SELECT macrolocal_cluster_id, cluster_id, cluster_name, warehouse_ids FROM dim_cluster"):
        whs = {int(w) for w in str(d["warehouse_ids"] or "").split(",") if w.strip().isdigit()}
        name = (d["cluster_name"] or "").strip().lower()
        whs |= {r["warehouse_id"] for r in snap if (d["cluster_id"] and r["cluster_id"] == d["cluster_id"])
                or (name and (r["cluster_name"] or "").strip().lower() == name)}
        if whs:
            out[d["macrolocal_cluster_id"]] = whs
    return out


def arrivals(shop, stamp=None):
    """По поставке и SKU: начало приёмки и день, когда доступный остаток на складе назначения вырос на привезённое.

    Рост = доступно сейчас − доступно в последнем снимке до начала приёмки + продано с этого склада между снимками
    (проданное успело уйти из остатка). Снимки раз в день: день «в продаже» — первый снимок, где рост ≥ ждём шт.
    Склада хранения нет (кросс-докинг: Озон отдаёт `storage_warehouse` только для прямых поставок) — по всему
    кластеру поставки: остаток всех его складов, продажи с них (1.21.0)."""
    stamp = stamp or config.iso(config.now_utc())
    start = _acceptance_start(shop)
    if not start:
        return []
    at = {r["date_msk"]: r["at"] for r in db.rows(
        "SELECT date_msk, MIN(snapshot_at) at FROM snap_stock_cluster WHERE shop=? GROUP BY date_msk", (shop,))}
    snaps = sorted(at)
    rows = db.rows("""SELECT o.order_id, o.order_number, o.supply_id, o.state, o.cluster_id, o.cluster_name,
                             o.storage_warehouse_id, o.storage_warehouse_name, i.sku, i.offer_id, i.qty_declared,
                             i.qty_accepted
                      FROM hist_supply_order o JOIN hist_supply_order_item i
                        ON i.shop=o.shop AND i.order_id=o.order_id AND i.supply_id=o.supply_id
                      WHERE o.shop=? AND o.state NOT IN (%s)""" % ",".join("?" * len(NOT_ARRIVED)),
                   [shop] + list(NOT_ARRIVED))
    rows = [r for r in rows if r["order_id"] in start]
    stock = {}
    cl_wh = None
    out = []
    for r in rows:
        db.checkpoint()
        t0, src = start[r["order_id"]]
        q = r["qty_accepted"] if r["qty_accepted"] is not None else r["qty_declared"]
        x = {"shop": shop, "order_id": r["order_id"], "supply_id": r["supply_id"], "sku": r["sku"],
             "offer_id": r["offer_id"], "order_number": r["order_number"], "state": r["state"],
             "cluster_id": r["cluster_id"], "cluster_name": r["cluster_name"],
             "storage_warehouse_id": r["storage_warehouse_id"], "storage_warehouse_name": r["storage_warehouse_name"],
             "acceptance_started_at": t0, "acceptance_started_date": ru_date(t0), "acceptance_started_source": src,
             "qty_declared": r["qty_declared"], "qty_accepted": r["qty_accepted"], "qty_expected": q,
             "stock_before_date": None, "stock_before": None, "first_rise_date": None, "stocked_date": None,
             "stock_rise": None, "sold_since": None, "stock_rise_share": None, "days_to_stock": None,
             "overlap_orders": None, "computed_at": stamp}
        out.append(x)
        wh, cid = r["storage_warehouse_id"], r["cluster_id"]
        if not wh and cid and cl_wh is None:
            cl_wh = _cluster_warehouses(shop)
        if wh:
            whs, where, arg = [wh], "warehouse_id=?", wh
        elif cid and cl_wh.get(cid):
            whs = sorted(cl_wh[cid])
            where, arg = "warehouse_id IN (%s)" % ",".join("?" * len(whs)), whs
        else:
            x["status"] = "неизвестен склад"
            continue
        x["_place"] = (wh, cid) if wh else (None, cid)
        key = (x["_place"], r["sku"])
        if key not in stock:
            have = {s["date_msk"]: s["av"] for s in db.rows(
                """SELECT date_msk, SUM(COALESCE(available,0)) av FROM snap_stock_cluster
                   WHERE shop=? AND sku=? AND %s GROUP BY date_msk""" % where,
                [shop, r["sku"]] + (arg if isinstance(arg, list) else [arg]))}
            stock[key] = [(d, at[d], have.get(d, 0)) for d in snaps]   # нет строки в снимке — на складе 0
        series = stock[key]
        before = [s for s in series if s[1] and s[1] <= t0]
        if not before:
            x["status"] = "нет снимка остатков до приёмки"
            continue
        d0, at0, base = before[-1]
        x.update(stock_before_date=d0, stock_before=base)
        rise = sold = None
        sales = _sold_at(shop, whs, r["sku"], at0, [t for _, t, _ in series if t and t > t0])
        for d, at1, av in series:
            if not at1 or at1 <= t0:
                continue
            sold = sales.get(at1, 0)
            rise = av - base + sold
            if rise > 0 and x["first_rise_date"] is None:
                x["first_rise_date"] = d
            if q and rise >= q:
                x["stocked_date"] = d
                break
        if rise is not None:
            x.update(stock_rise=rise, sold_since=sold, stock_rise_share=round(rise / q, 3) if q else None)
        if x["stocked_date"]:
            x["days_to_stock"] = (date.fromisoformat(x["stocked_date"]) -
                                  date.fromisoformat(x["acceptance_started_date"])).days
            x["status"] = "в продаже"
        elif x["first_rise_date"]:
            x["status"] = "частично в продаже"
        else:
            x["status"] = "приёмка, остаток не вырос"
    # другие заявки того же SKU на тот же склад, принимаемые одновременно, — их прирост смешивается
    nearby = {}
    for x in out:
        nearby.setdefault((x["sku"], x.get("_place")), []).append(x)
    for x in out:
        if not x["stock_before_date"]:
            continue
        end = x["stocked_date"] or "9999"
        other = sorted({str(y["order_id"]) for y in nearby[(x["sku"], x.get("_place"))]
                        if y["order_id"] != x["order_id"]
                        and x["stock_before_date"] <= (y["acceptance_started_date"] or "") <= end})
        x["overlap_orders"] = ",".join(other) or None
    for x in out:
        x.pop("_place", None)
    return out


def view(shop):
    """Для «Поставок» и страницы: что едет (SKU × кластер × дата) и срок поставки по кластерам."""
    return {"eta": db.rows("""SELECT * FROM mart_supply_eta WHERE shop=? ORDER BY eta_date IS NULL, eta_date, cluster_name,
                              sku""", (shop,)),
            "lead_time": db.rows("SELECT * FROM supply_lead_time WHERE shop=? ORDER BY orders DESC", (shop,)),
            "arrival": db.rows("""SELECT * FROM supply_arrival WHERE shop=? ORDER BY acceptance_started_at DESC,
                                  order_id, sku""", (shop,)),
            "today": date.today().isoformat()}
