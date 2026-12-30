"""Движение остатков партии: сколько было, продано, осталось и сколько вернулось в продажу (2.6.0).

snap_stock_cluster хранит один снимок в день, а остатки спрашивают чаще (просьбы вкладки «Цены»). Журнал stock_log —
каждый ответ /v1/analytics/stocks, сложенный по SKU, с точным временем ответа. Берётся из сохранённых сырых ответов
(sync), поэтому прошлые дни появляются сразу.

вернулось = остаток в конце − остаток в начале + продано − поступило. Продано — заказы FBO, созданные между ответами,
кроме отменённых на сейчас: заказ, созданный и отменённый внутри промежутка, остаток не меняет.
"""
import os
import tempfile
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from operator import itemgetter

from . import config, db, raw, xlsx
from .collectors.util import intv

METHOD = "/v1/analytics/stocks"
FIRST_DAYS = 14             # сколько прошлых дней взять из сырых ответов в первый раз
GAP_MIN = 10                # ответы ближе — один и тот же снимок (сотни SKU приходят по очереди)
FIELDS = [("available", "available_stock_count"), ("valid", "valid_stock_count"), ("transit", "transit_stock_count"),
          ("requested", "requested_stock_count"), ("replenishment", "inbound_replenishment"),
          ("returns_in", "return_from_customer_stock_count"), ("not_sold", "stock_not_being_sold"),
          ("other", "other_stock_count")]
LAGS = (0, 15, 30, 60, 120, 240)


def _add(iso, **kw):
    return config.iso(_dt(iso) + timedelta(**kw))


def _dt(iso):
    d = datetime.fromisoformat(str(iso).replace(" ", "T").replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _msk(iso):
    return _dt(iso).astimezone(config.MSK).strftime("%Y-%m-%d %H:%M") if iso else None


def sync(shop):
    """Дописать в stock_log ответы, которых там ещё нет."""
    last = db.rows("SELECT MAX(raw_id) m FROM stock_log WHERE shop=?", (shop,))[0]["m"] or 0
    since = config.iso(config.now_utc() - timedelta(days=FIRST_DAYS))
    n = 0
    for f in db.rows("SELECT id, file FROM raw_responses WHERE shop=? AND method=? AND http_status=200 AND id>? "
                     "AND collected_at>=? ORDER BY id", (shop, METHOD, last, since)):
        try:
            d = raw.load(f["file"])
        except (OSError, ValueError, EOFError):
            continue
        by = {}
        for it in (d.get("response") or {}).get("items") or []:
            sku = intv(it.get("sku"))
            if sku:
                if sku not in by:
                    by[sku] = {k: 0 for k, _ in FIELDS}
                r = by[sku]
                for k, src in FIELDS:
                    r[k] += intv(it.get(src)) or 0
        n += db.upsert("stock_log", [dict(r, shop=shop, sku=s, at=d["at"], raw_id=f["id"]) for s, r in by.items()]) \
            if by else 0
    return n


def find_group(group, shop=None):
    """(магазин, ключ, имя, [SKU]) — группа по ключу или имени; в нескольких магазинах — где больше свежих заказов."""
    rows = [r for r in db.rows("SELECT shop, sku, group_key, group_name FROM sku_groups")
            if str(group or "").strip().lower() in ((r["group_key"] or "").lower(), (r["group_name"] or "").lower())
            and (not shop or r["shop"] == shop)]
    if not rows:
        raise ValueError("Нет группы «%s» — имя смотрите во вкладке «Группы SKU»" % group)
    by = {}
    for r in rows:
        by.setdefault((r["shop"], r["group_key"]), []).append(r)
    since = (config.now_msk() - timedelta(days=7)).date().isoformat()

    def sold(k):
        q = ",".join("?" * len(by[k]))
        return db.rows("SELECT COUNT(*) n FROM hist_posting_item WHERE shop=? AND date_msk>=? AND sku IN (%s)" % q,
                       (k[0], since, *[r["sku"] for r in by[k]]))[0]["n"]
    best = max(by, key=sold)
    return best[0], best[1], by[best][0]["group_name"] or best[1], sorted({r["sku"] for r in by[best]})


def _load(shop, skus, since):
    q = ",".join("?" * len(skus))
    logs, orders, back, sup = {}, {}, {}, {}
    for r in db.stream("SELECT * FROM stock_log WHERE shop=? AND at>=? AND sku IN (%s) ORDER BY at, raw_id" % q,
                     (shop, since, *skus)):
        logs.setdefault(r["sku"], []).append(r)
    for r in db.stream("SELECT sku, created_at, quantity, status FROM hist_posting_item WHERE shop=? AND scheme='FBO' "
                     "AND created_at>=? AND sku IN (%s)" % q, (shop, _add(since, days=-1), *skus)):
        orders.setdefault(r["sku"], []).append((config.iso(_dt(r["created_at"])), r["quantity"] or 0,
                                                "cancel" in (r["status"] or "")))
    for r in db.stream("SELECT sku, type, quantity, final_moment FROM hist_return WHERE shop=? AND schema='FBO' "
                     "AND final_moment>=? AND sku IN (%s)" % q, (shop, since[:10], *skus)):
        back.setdefault(r["sku"], []).append((config.iso(_dt(r["final_moment"])), r["quantity"] or 0, r["type"]))
    for r in db.rows("SELECT i.sku, i.qty_accepted, i.qty_declared, o.accepted_at, o.order_number, o.state, a.stocked_date "
                     "FROM hist_supply_order_item i JOIN hist_supply_order o ON o.shop=i.shop AND o.order_id=i.order_id "
                     "AND o.supply_id=i.supply_id LEFT JOIN supply_arrival a ON a.shop=i.shop AND a.order_id=i.order_id AND "
                     "a.supply_id=i.supply_id AND a.sku=i.sku WHERE i.shop=? AND o.accepted_at>=? AND i.sku IN (%s)" % q,
                     (shop, _add(since, days=-5), *skus)):
        r["accepted_at"] = config.iso(_dt(r["accepted_at"]))
        sup.setdefault(r["sku"], []).append(r)
    # У ответов разные часовые пояса. Сортируем один раз после приведения к UTC.
    for by_sku in (orders, back):
        for rows in by_sku.values():
            rows.sort(key=itemgetter(0))
    return logs, orders, back, sup


def _between(rows, a, b):
    """Из отсортированных по времени строк берём (a, b]."""
    if not rows:
        return []
    start = bisect_right(rows, a, key=itemgetter(0))
    return rows[start:bisect_right(rows, b, lo=start, key=itemgetter(0))]


def flow(a, b, orders, back, sup):
    """Промежуток между двумя ответами одного SKU → строка движения."""
    t0, t1 = a["at"], b["at"]
    o = _between(orders, t0, t1)
    sold, cancelled = sum(q for _, q, c in o if not c), sum(q for _, q, c in o if c)
    came = sum((r["qty_accepted"] if r["qty_accepted"] is not None else r["qty_declared"]) or 0
               for r in sup or [] if r["accepted_at"] and t0 < r["accepted_at"] <= t1)
    return {"t0": t0, "t1": t1, "hours": (_dt(t1) - _dt(t0)).total_seconds() / 3600, "start": a["available"],
            "sold": sold, "end": b["available"], "came": came, "cancelled": cancelled,
            "back": b["available"] - a["available"] + sold - came,
            "ret": sum(q for _, q, _t in _between(back, t0, t1)),
            **{"d_" + k: b[k] - a[k] for k, _ in FIELDS[1:]}}


def total(parts):
    """Сумма по объёмам: время — самое раннее и самое позднее, часы — среднее (ответы разных SKU расходятся на секунды)."""
    out = {k: sum(p[k] for p in parts) for k in parts[0] if k not in ("t0", "t1", "hours")}
    return dict(out, t0=min(p["t0"] for p in parts), t1=max(p["t1"] for p in parts),
                hours=sum(p["hours"] for p in parts) / len(parts))


def snapshots(logs):
    """Ответы всех SKU → снимки партии: [{sku: строка}] (последний ответ SKU внутри GAP_MIN минут)."""
    out, prev = [], None
    for r in sorted((r for rs in logs.values() for r in rs), key=lambda r: (r["at"], r["raw_id"])):
        if prev is None or (_dt(r["at"]) - prev).total_seconds() > GAP_MIN * 60:
            out.append({})
        out[-1][r["sku"]] = r
        prev = _dt(r["at"])
    return out


def intervals(snaps, data):
    """Соседние снимки → [{sku: движение}]. SKU, по которому Озон в одном из снимков не ответил, пропускается."""
    _logs, orders, back, sup = data
    return [{s: flow(a[s], b[s], orders.get(s), back.get(s), sup.get(s)) for s in sorted(a.keys() & b.keys())}
            for a, b in zip(snaps, snaps[1:])]


def daily(snaps):
    """Снимки для таблицы по дням: первый снимок каждого дня по Москве и самый последний."""
    out, day = [], None
    for i, s in enumerate(snaps):
        d = _msk(min(r["at"] for r in s.values()))[:10]
        if d != day or i == len(snaps) - 1:
            out.append(s)
        day = d
    return out


HEAD = ["Начало (МСК)", "Конец (МСК)", "Часов", "Остаток в начале", "Продано", "Поступило по поставкам", "Остаток в конце",
        "Вернулось", "Вернулось в сутки", "Возвраты Озона, прибывшие на склад", "Заказано и уже отменено",
        "Готовится к продаже: изменение", "В поставках в пути: изменение", "В заявках: изменение",
        "Между складами: изменение", "Возвращается от покупателей: изменение", "Снято с продажи: изменение",
        "Прочее: изменение"]


def _row(p):
    return [_msk(p["t0"]), _msk(p["t1"]), round(p["hours"], 2), p["start"], p["sold"], p["came"], p["end"], p["back"],
            round(p["back"] / p["hours"] * 24, 1) if p["hours"] >= 1 else None, p["ret"], p["cancelled"]] + \
        [p["d_" + k] for k, _ in FIELDS[1:]]


NOTES = [
    "Вернулось = остаток в конце − остаток в начале + продано − поступило по поставкам. Минус означает, что из остатка ушло "
    "больше, чем заказали.",
    "Остаток — «доступно к продаже», как ответил Озон, без поправок. Время — точное время его ответа.",
    "Продано — заказы FBO между двумя ответами, вместе с оптом, кроме отменённых на сейчас. Отменённые — в своём столбце и "
    "в «Вернулось» не попадают, если заказ и отмена внутри одного промежутка.",
    "Возвраты Озона — отмены и возвраты, прибывшие на склад в этом промежутке. «Вернулось» близко к ним — причина в возвратах.",
    "«Готовится к продаже: изменение» примерно равно минус «Вернулось» — это товар, который был на складе и ещё не продавался.",
    "Лист «Запаздывание»: одно и то же «Вернулось» за весь срок при заказах, сдвинутых назад. Если виновато запаздывание "
    "остатков, за много дней оно почти исчезает: ошибка не больше продаж за время запаздывания.",
    "Поступило — принятое по акту (акта нет — заявленное), по времени начала приёмки. В продажу товар попадает позже: смотрите "
    "лист «Поставки».",
]


def report(group, shop=None, days=7):
    """→ {shop, group, sheets} для Excel."""
    shop, _key, name, skus = find_group(group, shop)
    sync(shop)
    data = _load(shop, skus, config.iso(config.now_utc() - timedelta(days=days)))
    logs, orders, _back, sup = data
    snaps = snapshots(logs)
    if len(snaps) < 2:
        raise ValueError("По группе «%s» меньше двух сохранённых ответов об остатках за %d дн." % (name, days))
    offer = {r["sku"]: r["offer_id"] for r in db.rows("SELECT sku, offer_id FROM sku_groups WHERE shop=?", (shop,))}
    title = {}
    for r in db.rows("SELECT sku, MAX(name) n FROM hist_posting_item WHERE shop=? AND sku IN (%s) GROUP BY sku"
                     % ",".join("?" * len(skus)), (shop, *skus)):
        title[r["sku"]] = r["n"]
    by_day, by_snap = intervals(daily(snaps), data), intervals(snaps, data)
    lag = []
    for s in sorted(logs):
        a, b = logs[s][0], logs[s][-1]
        if a["at"] != b["at"]:
            lag.append((s, b["available"] - a["available"] - flow(a, b, None, None, sup.get(s))["came"],
                        [sum(q for _, q, c in _between(orders.get(s), _add(a["at"], minutes=-m), _add(b["at"], minutes=-m))
                             if not c) for m in LAGS]))
    lags = [[offer.get(s) or s] + [d + n for n in sold] for s, d, sold in lag]
    lags.append(["Вся партия"] + [sum(d + sold[k] for _s, d, sold in lag) for k in range(len(LAGS))])
    own = ["Артикул", "SKU", "Товар"]

    def detail(parts):
        return [[offer.get(s), s, title.get(s)] + _row(p) for x in parts for s, p in x.items()]
    sheets = [
        ("По дням", HEAD, [_row(total(list(x.values()))) for x in by_day if x]),
        ("Дни по объёмам", own + HEAD, detail(by_day)),
        ("По снимкам", HEAD, [_row(total(list(x.values()))) for x in by_snap if x]),
        ("Снимки по объёмам", own + HEAD, detail(by_snap)),
        ("Запаздывание", ["Артикул"] + ["Заказы сдвинуты на %d мин" % m for m in LAGS], lags),
        ("Поставки", ["Артикул", "Заявка", "Статус", "Заявлено", "Принято", "Приёмка (МСК)", "Появилось в остатке"],
         [[offer.get(s), r["order_number"], r["state"], r["qty_declared"], r["qty_accepted"], _msk(r["accepted_at"]),
           r["stocked_date"]] for s in sorted(sup) for r in sup[s]]),
        ("Пояснения", ["Как читать"], [["Партия %s, магазин %s, снимков: %d" % (name, shop, len(snaps))]] + [[x] for x in NOTES]),
    ]
    return {"shop": shop, "group": name, "sheets": sheets}


def make_xlsx(group, shop=None, days=7):
    r = report(group, shop, max(1, min(int(days), FIRST_DAYS)))
    fd, path = tempfile.mkstemp(suffix=".xlsx", dir=config.DATA_DIR, prefix="stockflow_tmp_")
    os.close(fd)
    try:
        xlsx.write(path, r["sheets"])
    except BaseException:
        os.remove(path)
        raise
    return path
