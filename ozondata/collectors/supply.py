"""Заявки на поставку FBO — только чтение. Полный список ежедневно и вручную, открытые заявки каждый час.

/v3/supply-order/list            — номера заявок (все статусы, постранично по last_id, до 100 за раз);
/v3/supply-order/get             — заявка: статус, дата создания, пункт отгрузки, таймслот, поставки (у каждой —
                                   кластер размещения, склад хранения, bundle_id состава), до 50 заявок за раз;
/v1/supply-order/bundle          — состав поставки по bundle_id: SKU, артикул, заявлено шт;
/v1/supply-order/act/product/get — акт приёмки по поставке: сколько принято (fact_quantity) — один раз, когда
                                   приёмка закончена.

Завершённые без акта проверяются по очереди, за один сбор до 30 или 100 актов. Закрытые (принята и акт получен, отменена, отклонена,
просрочена) повторно не запрашиваются. Смены статусов копятся в hist_supply_order_state: каждый новый статус с датой
обновления из Озона (state_updated_date) и моментом, когда программа его увидела.
"""
import json
import logging
from datetime import date, timedelta

from .. import config, db
from ..http import ApiError
from ..perfreport import ru_date
from . import register
from .util import chunks, intv, step

log = logging.getLogger("ozondata.supply")

ALL_STATES = ["DATA_FILLING", "READY_TO_SUPPLY", "ACCEPTED_AT_SUPPLY_WAREHOUSE", "IN_TRANSIT",
              "ACCEPTANCE_AT_STORAGE_WAREHOUSE", "REPORTS_CONFIRMATION_AWAITING", "REPORT_REJECTED", "COMPLETED",
              "REJECTED_AT_SUPPLY_WAREHOUSE", "CANCELLED", "OVERDUE"]
# закрытые: больше не меняются. COMPLETED закрывается только после того, как получен акт приёмки
CLOSED = {"COMPLETED", "REJECTED_AT_SUPPLY_WAREHOUSE", "CANCELLED", "OVERDUE"}
# приёмка на складе началась или закончилась — товар доехал
ACCEPTED = ["ACCEPTANCE_AT_STORAGE_WAREHOUSE", "REPORTS_CONFIRMATION_AWAITING", "REPORT_REJECTED", "COMPLETED"]
ACTS_AFTER = {"REPORTS_CONFIRMATION_AWAITING", "REPORT_REJECTED", "COMPLETED"}
STABLE_BUNDLES = ACTS_AFTER | {"ACCEPTED_AT_SUPPLY_WAREHOUSE", "IN_TRANSIT", "ACCEPTANCE_AT_STORAGE_WAREHOUSE"}
LIST_PAGE = 100
GET_PAGE = 50
BUNDLE_PAGE = 100
ACTS_SHORT, ACTS_FULL = 30, 100     # сколько актов спросить за ежечасный и за полный сбор (по 2 с на акт)
ACT_FRESH_DAYS = 2                  # статус сменился недавно — ежечасно ждём акт; дальше — раз в ACT_AGAIN_H часов
ACT_AGAIN_H = 20


def list_ids(ctx, hourly=False):
    states = [s for s in ALL_STATES if s not in CLOSED] if hourly else ALL_STATES
    out, last, seen = [], "", set()
    while True:
        step(ctx, text="Список %sзаявок, страница %d" % ("открытых " if hourly else "", len(seen) + 1))
        r = ctx.seller.post("/v3/supply-order/list", {"filter": {"states": states}, "limit": LIST_PAGE,
                                                      "sort_by": "ORDER_CREATION", "sort_dir": "DESC",
                                                      **({"last_id": last} if last else {})})
        ids = [intv(x) for x in r.get("order_ids") or []]
        out += [i for i in ids if i]
        last = r.get("last_id") or ""
        if not ids or not last:
            return out
        if last in seen:
            raise ApiError(0, "Повтор страницы заявок", "/v3/supply-order/list")
        seen.add(last)


def bundle(ctx, bundle_id):
    out, last, seen = [], "", set()
    while True:
        r = ctx.seller.post("/v1/supply-order/bundle", {"bundle_ids": [bundle_id], "limit": BUNDLE_PAGE,
                                                        **({"last_id": last} if last else {})})
        out += r.get("items") or []
        last = r.get("last_id") or ""
        if not r.get("has_next"):
            return out
        if not last or last in seen:
            raise ApiError(0, "Нет нового курсора состава поставки", "/v1/supply-order/bundle")
        seen.add(last)


def accepted_qty(ctx, supply_id):
    """{sku: принято шт} по актам приёмки поставки (несколько актов — сумма). Пустой словарь — акт ещё не готов,
    None — запрос не удался. В обоих случаях принятое количество неизвестно."""
    if ctx.extra.get("acts_paused"):           # Озон уже ответил «слишком часто» — остальные акты в следующий раз
        return None
    try:
        r = ctx.seller.post("/v1/supply-order/act/product/get", {"supply_id": supply_id}, retries=1)
    except ApiError as e:
        # лимит запросов или сбой у одного акта не останавливает сбор остальных заявок: акт спросим в следующий раз.
        # На лимит (429) Озон просит ждать по минуте на запрос — до конца сбора акты больше не спрашиваем (1.21.1)
        log.warning("акт поставки %s: %s", supply_id, e)
        if e.status == 429:
            ctx.extra["acts_paused"] = True
            log.warning("%s: лимит актов приёмки — остальные акты в следующем сборе", ctx.code)
        return None
    out = {}
    for act in r.get("supply_acts") or []:
        if act.get("type") not in (None, "", "ACCEPTANCE", "UNSPECIFIED"):
            continue
        for it in act.get("items") or []:
            sku = intv((it.get("sku_info") or {}).get("sku") or it.get("sku"))
            if sku:
                out[sku] = out.get(sku, 0) + (intv(it.get("fact_quantity")) or 0)
    return out


ACT_WAIT_DAYS = 30    # акта нет столько дней после завершения заявки — больше не спрашиваем (у старых его нет вовсе)
RECHECK_DAYS = 90     # до 1.16.1 пустой акт записывался как «принято 0» и заявка закрывалась — такие перепроверяем


def _empty_acts(shop):
    """Закрытые принятые заявки за RECHECK_DAYS дней, где по всем поставкам записано «принято 0» (не пусто): акт, скорее
    всего, был пустой. Закрытые без акта (пусто, 1.21.1) не перепроверяются."""
    since = (config.now_utc().date() - timedelta(days=RECHECK_DAYS)).isoformat()
    return {r["order_id"] for r in db.rows(
        f"""SELECT order_id FROM hist_supply_order WHERE shop=? AND is_closed=1 AND state IN ({",".join("?" * len(ACTS_AFTER))})
            AND COALESCE(created_date_msk, accepted_date, '9999') >= ?
            GROUP BY order_id HAVING SUM(COALESCE(qty_declared, 0)) > 0 AND SUM(qty_accepted) = 0""",
        (shop, *sorted(ACTS_AFTER), since))}


def _cluster_names(shop, out):
    """Название кластера размещения: из справочника /v1/cluster/list (dim_cluster), иначе — из снимка остатков
    (там свои ID кластеров, совпадают редко)."""
    for cid, name in db.tuples("""SELECT cluster_id, cluster_name FROM snap_stock_cluster
                                 WHERE shop=? AND cluster_name IS NOT NULL ORDER BY date_msk DESC, rowid DESC""",
                               (shop,)):
        out.setdefault(cid, name)


def clusters(ctx):
    """Справочник кластеров → dim_cluster. Ошибка — не беда: останется прошлый справочник."""
    rows = []
    for kind in ("CLUSTER_TYPE_OZON", "CLUSTER_TYPE_CIS"):
        try:
            r = ctx.seller.post("/v1/cluster/list", {"cluster_type": kind})
        except ApiError as e:                       # справочник необязателен; «Остановить» (BaseException) — дальше
            log.warning("%s: /v1/cluster/list %s — %s", ctx.code, kind, e)
            continue
        for c in r.get("clusters") or []:
            mid = intv(c.get("macrolocal_cluster_id"))
            if not mid:
                continue
            whs = sorted({intv(w.get("warehouse_id")) for lc in c.get("logistic_clusters") or []
                          for w in lc.get("warehouses") or [] if intv(w.get("warehouse_id"))})
            rows.append({"macrolocal_cluster_id": mid, "cluster_id": intv(c.get("id")), "cluster_name": c.get("name"),
                         "cluster_type": c.get("type") or kind, "warehouse_ids": ",".join(str(w) for w in whs)})
    return db.upsert("dim_cluster", rows)


def parse_order(shop, o, names):
    """Заявка /v3/supply-order/get → строки hist_supply_order (по одной на поставку)."""
    ts = (o.get("timeslot") or {})
    slot = ts.get("timeslot") or {}
    tz = (ts.get("timezone_info") or {}).get("offset")
    rows = []
    supplies = o.get("supplies") or [{}]
    for s in supplies:
        st = s.get("storage_warehouse") or {}
        cid = intv(s.get("macrolocal_cluster_id"))
        rows.append({
            "shop": shop, "order_id": intv(o.get("order_id")), "supply_id": intv(s.get("supply_id")) or 0,
            "order_number": o.get("order_number"), "created_at": o.get("created_date"),
            "created_date_msk": ru_date(o.get("created_date")), "state": o.get("state"),
            "state_updated_at": o.get("state_updated_date"), "supply_state": s.get("state") or s.get("supply_state"),
            "dropoff_warehouse_id": intv((o.get("dropoff_warehouse") or {}).get("warehouse_id")),
            "dropoff_warehouse_name": (o.get("dropoff_warehouse") or {}).get("name"),
            "storage_warehouse_id": intv(st.get("warehouse_id")), "storage_warehouse_name": st.get("name"),
            "cluster_id": cid, "cluster_name": names.get(cid), "bundle_id": s.get("bundle_id"),
            "timeslot_from": slot.get("from"), "timeslot_to": slot.get("to"), "timeslot_tz_offset": intv(tz),
            # таймслот — по местному времени склада: дата прибытия — его дата как есть
            "eta_date": (slot.get("from") or "")[:10] or (st.get("arrival_date") or "")[:10] or None,
            "arrival_date": st.get("arrival_date"),
        })
    return rows


def _history(shop, oid, state, updated, now):
    """Новый статус заявки → hist_supply_order_state (первое появление статуса не перезаписывается)."""
    if not state:
        return
    if db.rows("SELECT 1 FROM hist_supply_order_state WHERE shop=? AND order_id=? AND state=?", (shop, oid, state)):
        return
    db.upsert("hist_supply_order_state", [{"shop": shop, "order_id": oid, "state": state,
                                           "state_updated_at": updated, "seen_at": now}])


def _accepted(hist):
    """Когда товар доехал: дата смены статуса на «приёмка на складе»; если её не застали — дата первого
    увиденного статуса после приёмки (верхняя граница)."""
    h = {r["state"]: r["state_updated_at"] for r in hist}
    for st in ACCEPTED:
        if h.get(st):
            return h[st], "state_" + {"ACCEPTANCE_AT_STORAGE_WAREHOUSE": "acceptance"}.get(st, st.lower())
    return None, None


def _order_ids(ctx, hourly):
    ids = dict.fromkeys(list_ids(ctx, hourly))
    if hourly:
        # Исчезновение из открытых — тоже изменение: забрать финальный статус и акт.
        for oid, in db.tuples("""SELECT DISTINCT order_id FROM hist_supply_order
                                 WHERE shop=? AND COALESCE(is_closed,0)=0 AND state IS NOT 'COMPLETED'
                                 ORDER BY order_id DESC""", (ctx.code,)):
            ids.setdefault(oid, None)
        # Старым завершённым нужен только акт. Не читать сотни заявок, пока очередь до них не дойдёт.
        now = config.now_utc()
        for oid, in db.tuples("""SELECT order_id FROM hist_supply_order
                                 WHERE shop=? AND COALESCE(is_closed,0)=0 AND state='COMPLETED'
                                   AND (qty_accepted IS NULL OR act_checked_at IS NULL)
                                   AND (act_checked_at IS NULL OR act_checked_at<=? OR state_updated_at>=?)
                                 GROUP BY order_id ORDER BY MIN(COALESCE(act_checked_at,'')), order_id DESC LIMIT ?""",
                              (ctx.code, config.iso(now - timedelta(hours=ACT_AGAIN_H)),
                               config.iso(now - timedelta(days=ACT_FRESH_DAYS)), ACTS_SHORT)):
            ids.setdefault(oid, None)
        return list(ids)
    closed = {oid for oid, in db.tuples("""SELECT order_id FROM hist_supply_order WHERE shop=?
                                          GROUP BY order_id HAVING MIN(COALESCE(is_closed,0))=1""", (ctx.code,))}
    closed -= _empty_acts(ctx.code)
    return [i for i in ids if i not in closed]


def _confirmed(old, state):
    """У соседних поставок одной завершённой заявки акты могут появляться в разные дни."""
    return (old and state == old["state"] == "COMPLETED" and old["act_checked_at"]
            and old["qty_accepted"] is not None and not old["is_closed"])


def _acts_to_ask(orders, was, short):
    """{supply_id}: у каких поставок спросить акт в этом сборе. Первыми — ни разу не спрошенные (от новых к старым),
    потом — спрошенные раньше всех: так за несколько сборов доходит очередь до каждой."""
    now = config.now_utc()
    again, fresh = config.iso(now - timedelta(hours=ACT_AGAIN_H)), config.iso(now - timedelta(days=ACT_FRESH_DAYS))
    out = []
    for o in orders:
        if o.get("state") not in ACTS_AFTER:
            continue
        for s in o.get("supplies") or []:
            sid = intv(s.get("supply_id"))
            old = was.get((intv(o.get("order_id")), sid)) or {}
            at = old.get("act_checked_at") or ""
            if not sid or _confirmed(old, o["state"]):
                continue
            if (short and at > again and old.get("state") == o.get("state")
                    and str(o.get("state_updated_date") or "") < fresh):
                continue
            out.append((at, sid))
    out.sort(key=lambda x: x[0])             # устойчиво: при равном времени порядок Озона — от новых заявок
    return {sid for _, sid in out[:ACTS_SHORT if short else ACTS_FULL]}


def _known_items(old, row):
    """После отгрузки используем лишь полный состав той же поставки и той же версии заявки."""
    if (not old or row["state"] not in STABLE_BUNDLES or not row["state_updated_at"]
            or not old["items_count"] or not row["bundle_id"]
            or any(old[k] != row[k] for k in ("bundle_id", "state", "state_updated_at", "supply_state"))):
        return None
    items = db.rows("""SELECT sku, offer_id, product_id, qty_declared quantity FROM hist_supply_order_item
                       WHERE shop=? AND order_id=? AND supply_id=? ORDER BY rowid""",
                    (row["shop"], row["order_id"], row["supply_id"]))
    if len(items) == old["items_count"] and sum(x["quantity"] or 0 for x in items) == old["qty_declared"]:
        return items
    return None


@register(name="supply_orders", title="Заявки на поставку FBO", group="supply", kind="history", schedule="daily",
          order=55, tables=["hist_supply_order", "hist_supply_order_item", "hist_supply_order_state", "dim_cluster",
                            "mart_supply_eta", "supply_lead_time", "supply_arrival"])
def run(ctx):
    from .. import supply
    shop = ctx.code
    now = config.iso(config.now_utc())
    short = ctx.extra.get("short") and not ctx.extra.get("export") and not ctx.extra.get("date_from")
    hourly = bool(short and db.rows("""SELECT 1 FROM run_methods WHERE shop=? AND collector='supply_orders'
                                      AND status='ok' LIMIT 1""", (shop,)))
    ids = _order_ids(ctx, hourly)
    if not hourly or (ids and not db.rows("SELECT 1 FROM dim_cluster LIMIT 1")):
        step(ctx, 0, len(ids), "Справочник кластеров")
        clusters(ctx)
    names = dict(db.tuples("SELECT macrolocal_cluster_id, cluster_name FROM dim_cluster WHERE cluster_name IS NOT NULL"))
    orders, was = [], {}
    for part in chunks(ids, GET_PAGE):
        step(ctx, text="Статусы заявок, получено %d из %d" % (len(orders), len(ids)))
        r = ctx.seller.post("/v3/supply-order/get", {"order_ids": [str(i) for i in part]})
        orders.extend(r.get("orders") or [])
        was.update({(x["order_id"], x["supply_id"]): x for x in db.rows(
            f"""SELECT order_id, supply_id, state, state_updated_at, supply_state, bundle_id,
                       items_count, qty_declared, qty_accepted, act_checked_at, is_closed
                FROM hist_supply_order WHERE shop=? AND order_id IN ({",".join("?" * len(part))})""",
            (shop, *part))})
    if any(intv(s.get("macrolocal_cluster_id")) not in names for o in orders for s in o.get("supplies") or []):
        _cluster_names(shop, names)
    ask = _acts_to_ask(orders, was, short)
    n = 0
    for i, o in enumerate(orders):
        n += _save(ctx, o, names, now, was, ask, i, len(orders))
    step(ctx, len(orders), len(ids), "Получено заявок %d из %d" % (len(orders), len(ids)))
    if not ctx.extra.get("derive"):       # иначе то же самое посчитает runner в конце сбора
        supply.rebuild(shop)
    log.info("%s: заявки на поставку — обновлено %d из %d, сбор %s", shop, n, len(ids),
             "почасовой" if hourly else "полный")
    return n


def _act_too_old(o):
    """Заявка завершена больше ACT_WAIT_DAYS дней назад: акта уже не будет — закрываем с «принято» неизвестно."""
    if o.get("state") != "COMPLETED":
        return False
    t = str(o.get("state_updated_date") or "")[:10]
    try:
        return bool(t) and (config.now_utc().date() - date.fromisoformat(t)).days > ACT_WAIT_DAYS
    except ValueError:
        return False


def _save(ctx, o, names, now, was, ask, checked, total):
    shop = ctx.code
    rows = parse_order(shop, o, names)
    oid = rows[0]["order_id"]
    if not oid:
        return 0
    _history(shop, oid, o.get("state"), o.get("state_updated_date"), now)
    hist = db.rows("""SELECT state, state_updated_at, seen_at FROM hist_supply_order_state WHERE shop=? AND order_id=?
                      ORDER BY COALESCE(state_updated_at, seen_at)""", (shop, oid))
    acc_at, acc_src = _accepted(hist)
    state_history = json.dumps([{"state": h["state"], "at": h["state_updated_at"] or h["seen_at"]}
                                for h in hist], ensure_ascii=False)
    items = []
    done = True
    for i, r in enumerate(rows):
        label = "Заявка %d из %d, поставка %d из %d" % (checked + 1, total, i + 1, len(rows))
        done_count = checked + i / len(rows)
        step(ctx, done_count, total, label + " · состав")
        sid = r["supply_id"]
        old = was.get((oid, sid))
        lst = _known_items(old, r)
        if lst is None:
            lst = bundle(ctx, r["bundle_id"]) if r["bundle_id"] else []
        acc = None
        r["act_checked_at"] = old["act_checked_at"] if old and old["state"] == r["state"] else None
        if r["state"] in ACTS_AFTER and sid:
            answered = False
            if sid in ask and not ctx.extra.get("acts_paused"):
                step(ctx, done_count, total, label + " · акт приёмки")
                result = accepted_qty(ctx, sid)
                if result is not None:
                    answered = True
                    r["act_checked_at"] = now
                    acc = result or None
            if acc is None:
                # На пропуск, сбой и временно пустой ответ сохраняем известные количества по SKU.
                if old and old["qty_accepted"] is not None:
                    acc = dict(db.tuples("""SELECT sku, qty_accepted FROM hist_supply_order_item
                                            WHERE shop=? AND order_id=? AND supply_id=? AND qty_accepted IS NOT NULL""",
                                         (shop, oid, sid))) or None
                if not (answered and _act_too_old(o)) and not (acc and _confirmed(old, r["state"])):
                    done = False
                    if acc and r["state"] == "COMPLETED":
                        r["act_checked_at"] = None  # принятое до завершения ещё нужно подтвердить
        elif o.get("state") == "COMPLETED":
            done = False
        by = {}
        for it in lst:
            sku = intv(it.get("sku"))
            if not sku:
                continue
            x = by.setdefault(sku, {"shop": shop, "order_id": oid, "supply_id": r["supply_id"], "sku": sku,
                                    "offer_id": it.get("offer_id") or it.get("contractor_item_code"),
                                    "product_id": intv(it.get("product_id")), "qty_declared": 0, "qty_accepted": None})
            x["qty_declared"] += intv(it.get("quantity")) or 0
        if acc is not None:
            for sku, q in acc.items():
                by.setdefault(sku, {"shop": shop, "order_id": oid, "supply_id": r["supply_id"], "sku": sku,
                                    "offer_id": None, "product_id": None, "qty_declared": 0, "qty_accepted": None})
            for x in by.values():
                x["qty_accepted"] = acc.get(x["sku"], 0)
        items += by.values()
        r.update(items_count=len(by), qty_declared=sum(x["qty_declared"] for x in by.values()),
                 qty_accepted=sum(x["qty_accepted"] for x in by.values()) if acc is not None else None,
                 accepted_at=acc_at, accepted_date=ru_date(acc_at) if acc_at else None, accepted_source=acc_src,
                 state_history=state_history, first_seen_at=now)
    for r in rows:
        r["is_closed"] = int(o.get("state") in CLOSED and done)
    c = db.connect()
    with db.transaction(c):
        c.execute("DELETE FROM hist_supply_order_item WHERE shop=? AND order_id=?", (shop, oid))
        db.upsert("hist_supply_order", rows)
        db.upsert("hist_supply_order_item", items)
    return 1
