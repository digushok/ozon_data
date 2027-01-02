"""Себестоимость по поставкам на Озон: у каждой поставки своя цена, проданное списывается по очереди поставок.

Цена — на товар в заявке (dim_cost_supply: order_id, sku). Пока у товара нет ни одной такой цены, всё считается по
обычной себестоимости (finance.costs). Очередь начинается с первой поставки с ценой:
  старый остаток (свободный на складах накануне её приёмки) по обычной себестоимости → эта поставка → следующие.
Поставка без своей цены берёт цену предыдущей. Возврат кладёт штуку обратно в начало очереди по той же цене
(карты и флешки — нет: возврат у них потеря). Списанное Озоном забирает из очереди так же, как продажа.
"""
from collections import deque

from . import db

# товар доехал: приёмка на складе началась или закончилась
ARRIVED = ("ACCEPTANCE_AT_STORAGE_WAREHOUSE", "REPORTS_CONFIRMATION_AWAITING", "REPORT_REJECTED", "COMPLETED")
GONE = ("CANCELLED", "REJECTED_AT_SUPPLY_WAREHOUSE", "OVERDUE", "DATA_FILLING")


def prices(shop):
    return {(r["order_id"], r["sku"]): r["cost"] for r in db.rows(
        "SELECT order_id, sku, cost FROM dim_cost_supply WHERE shop=?", (shop,))}


def _items(shop):
    """Заявки × товар, от старых к новым. Заявка через вРЦ — несколько поставок, товар в ней один раз."""
    return db.rows("""SELECT o.order_id, i.sku, MAX(o.order_number) order_number, MAX(i.offer_id) offer_id,
                             MIN(COALESCE(o.accepted_date, o.eta_date, o.created_date_msk)) date,
                             SUM(COALESCE(i.qty_accepted, i.qty_declared, 0)) qty,
                             MAX(CASE WHEN o.state IN (%s) THEN 1 ELSE 0 END) arrived,
                             MAX(o.state) state
                      FROM hist_supply_order o JOIN hist_supply_order_item i
                        ON i.shop=o.shop AND i.order_id=o.order_id AND i.supply_id=o.supply_id
                      WHERE o.shop=? AND o.state NOT IN (%s)
                      GROUP BY o.order_id, i.sku ORDER BY date, o.order_id""" %
                   (",".join("?" * len(ARRIVED)), ",".join("?" * len(GONE))), (*ARRIVED, shop, *GONE))


def lots(shop, base):
    """SKU с ценой хотя бы в одной поставке → (день начала очереди, [(день приёмки, штук, цена)])."""
    own = prices(shop)
    if not own:
        return {}
    priced = {sku for _, sku in own}
    out = {}
    for r in _items(shop):
        sku = r["sku"]
        if sku not in priced or not r["arrived"] or not r["qty"]:
            continue
        price = own.get((r["order_id"], sku))
        if sku not in out:
            if price is None:
                continue                        # поставки до первой цены — это старый остаток
            out[sku] = (r["date"], [])
        queue = out[sku][1]
        queue.append((r["date"], r["qty"], price if price is not None else queue[-1][2]))
    for sku, (start, queue) in out.items():
        left = db.rows("""SELECT SUM(COALESCE(available, 0)) n FROM snap_stock_cluster
                          WHERE shop=? AND sku=? AND date_msk=(SELECT MAX(date_msk) FROM snap_stock_cluster
                                                               WHERE shop=? AND sku=? AND date_msk<?)""",
                       (shop, sku, shop, sku, start))[0]["n"]
        if left:
            queue.insert(0, ("", left, base.get(sku)))
    return out


def walk(queue, days, lossy):
    """days: [(день, продано, вернули, списано)] по порядку → {день: (себестоимость продаж с учётом возвратов,
    из них возвраты-потери, из них списанное)}; None — цена какой-то штуки неизвестна."""
    waiting = deque(queue)
    stock, taken, out = deque(), [], {}
    last = queue[0][2]

    def take(n):
        nonlocal last
        got = []
        while n > 0:
            if stock:
                q, p = stock[0]
                k = min(q, n)
                if k == q:
                    stock.popleft()
                else:
                    stock[0] = (q - k, p)
                last = p
            else:
                k, p = n, last                   # продано больше, чем знаем о поставках, — по последней цене
            got.append((k, p))
            n -= k
        return got

    def money(parts):
        return None if any(p is None for _, p in parts) else sum(k * p for k, p in parts)

    for day, sold, back, gone in days:
        while waiting and waiting[0][0] <= day:
            _, q, p = waiting.popleft()
            stock.append((q, p))
        used = take(sold)
        taken += used
        lost = take(gone)
        returned = []
        n = back
        while n > 0:                             # вернули: последние проданные
            k, p = taken.pop() if taken else (n, last)
            if k > n:
                taken.append((k - n, p))
                k = n
            returned.append((k, p))
            n -= k
        if not lossy:
            for k, p in reversed(returned):
                stock.appendleft((k, p))
        a, b, c = money(used), money(returned), money(lost)
        if a is None or b is None or c is None:
            out[day] = None
        else:
            out[day] = (a + c - (0 if lossy else b), b if lossy else 0, c)
    return out


def listing(shop, base):
    """Поставки для экрана: новые сверху, у каждой товары с ценой (своей и той, что действует)."""
    own = prices(shop)
    names = {r["sku"]: r for r in db.rows(
        """SELECT s.sku, s.offer_id, p.name FROM dim_sku s
           LEFT JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id WHERE s.shop=?""", (shop,))}
    orders, now = {}, {}
    for r in _items(shop):                       # от старых к новым: действующая цена переходит вперёд
        sku, price = r["sku"], own.get((r["order_id"], r["sku"]))
        if price is not None:
            now[sku] = price
        o = orders.setdefault(r["order_id"], {"order_id": r["order_id"], "number": r["order_number"],
                                              "date": r["date"], "arrived": bool(r["arrived"]), "items": []})
        n = names.get(sku) or {}
        o["items"].append({"sku": sku, "offer_id": n.get("offer_id") or r["offer_id"], "name": n.get("name"),
                           "qty": r["qty"], "cost": price, "used": now.get(sku, base.get(sku))})
    return sorted(orders.values(), key=lambda o: (o["date"] or "", o["order_id"]), reverse=True)


def save(shop, items):
    """items: [{order_id, sku, cost}] (cost пусто — убрать свою цену). → сколько строк."""
    up, rm = [], []
    for it in items:
        key = int(it["order_id"]), int(it["sku"])
        v = it.get("cost")
        if v in (None, ""):
            rm.append(key)
            continue
        v = float(str(v).replace(",", ".").replace(" ", ""))
        if v < 0:
            raise ValueError("Себестоимость не может быть меньше нуля")
        up.append({"shop": shop, "order_id": key[0], "sku": key[1], "cost": round(v, 2)})
    c = db.connect()
    with db.transaction(c):
        db.upsert("dim_cost_supply", up, c)
        c.executemany("DELETE FROM dim_cost_supply WHERE shop=? AND order_id=? AND sku=?", [(shop, *k) for k in rm])
    return len(up) + len(rm)
