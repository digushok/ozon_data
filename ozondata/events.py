"""Журнал событий: что менялось у товара, группы или магазина — и что было с заказами до и после.

Авто-события находятся по уже собранным данным (снимки цен, акций, остатков, рекламы, заказы) и пересчитываются
целиком после каждого сбора: повторный пересчёт даёт те же ключи, исчезнувшие — удаляются. Ручные события
(сбой карточки, отказ кластера в приёмке и т. п.) вносятся во вкладке «События» и не трогаются.

Окна «до/после»: после = [t, t+N ч), до = те же часы суток на целое число суток раньше
(N=12 → за сутки до, N=24 → за сутки до, N=36 → за двое) — чтобы не сравнивать ночь с днём.
"""
import bisect
from functools import lru_cache
from itertools import groupby
from operator import itemgetter
import logging
import math
from datetime import date, datetime, timedelta, timezone

from . import config, db

log = logging.getLogger("ozondata.events")

AUTO_TYPES = {
    "seller_price": "Цена продавца",
    "buyer_price": "Цена для покупателя",
    "action_in": "Вошёл в акцию",
    "action_out": "Вышел из акции",
    "auto_action": "Автоприменение акций",
    "price_index": "Индекс цены",
    "cluster_in": "Появился в кластере",
    "cluster_out": "Закончился в кластере",
    "stock_low": "Мало остатка",
    "ad_campaign": "Реклама: кампания",
    "ad_bid": "Реклама: ставка",
    "competitor_price": "Цены конкурентов WB",
    "competitor_stock": "Конкурент WB: наличие",
}
MANUAL_TYPES = {
    "installment_on": "Рассрочка подключена (Стало — стоимость в %)",
    "installment_off": "Рассрочка отключена",
    "bid_manual": "Ставка за клик вручную (было / стало, ₽)",
    "ads_on": "Реклама включена вручную",
    "ads_off": "Реклама отключена вручную",
    "review_score": "Оценка товара вручную (было / стало)",
    "review_count": "Число отзывов вручную (было / стало)",
    "card_fail": "Сбой карточки",
    "returns_unchecked": "Непроверенные возвраты на склад",
    "cluster_refused": "Кластер не принимает поставку",
    "clearance": "Распродажа остатков",
    "price_reason": "Причина изменения цены",
    "experiment": "Эксперимент",
    "other": "Другое",
}
# эксперимент: что менялось
EXP_CHANGES = {"price": "цена", "action": "акция", "ads": "реклама", "supply": "поставка"}
TYPES = dict(AUTO_TYPES, **MANUAL_TYPES)
COLORS = {"GREEN": "зелёный", "YELLOW": "жёлтый", "RED": "красный", "WITHOUT_INDEX": "без индекса",
          "SUPER": "супер", "GOOD": "выгодный", "AVG": "умеренный", "BAD": "невыгодный"}
MSK = timezone(timedelta(hours=3))


# ---------------- время ----------------

def ts(s):
    """ISO UTC ('2026-12-01T10:00:00Z', '…00.123Z', '…+00:00') → секунды."""
    if not s:
        return None
    s = str(s).replace(" ", "T")
    h = s[:19]
    try:
        # обычный вид Озона — быстрым разбором: strptime на сотнях тысяч строк занимал половину всего журнала
        if len(h) == 19 and h[4] == h[7] == "-" and h[10] == "T" and h[13] == h[16] == ":":
            d = datetime.fromisoformat(h)
        else:
            d = datetime.strptime(h, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        try:
            d = datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            return None
    tail = s[19:]
    off = 0
    for sign in ("+", "-"):
        if sign in tail:
            hh, _, mm = tail.split(sign, 1)[1].partition(":")
            try:
                off = (int(hh[:2]) * 60 + int((mm or "0")[:2])) * (1 if sign == "+" else -1)
            except ValueError:
                off = 0
    return d.replace(tzinfo=timezone.utc).timestamp() - off * 60


@lru_cache(maxsize=16384)
def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@lru_cache(maxsize=16384)
def msk(t):
    return datetime.fromtimestamp(t, MSK).strftime("%Y-%m-%d %H:%M")


@lru_cache(maxsize=2048)
def msk_to_ts(s):
    """'2026-12-01 10:30' / '2026-12-01T10:30' / '2026-12-01' по Москве → секунды."""
    s = str(s).replace("T", " ").strip()
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:len(datetime(2000, 1, 1).strftime(f))], f).replace(tzinfo=MSK).timestamp()
        except ValueError:
            continue
    raise ValueError("Не понял время: %s (нужно ГГГГ-ММ-ДД ЧЧ:ММ по Москве)" % s)


def median(v):
    v = sorted(v)
    if not v:
        return None
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def rnd(x, n=2):
    return None if x is None else round(x, n)


def _pct(a, b):
    return (b / a - 1) * 100 if a else None


# ---------------- данные ----------------

class Orders:
    """Заказы FBO без отмен, отсортированные по времени: по SKU, по группе, по магазину — для окон «до/после»."""

    def __init__(self, shop):
        self.groups = {r["sku"]: r["group_key"] for r in db.rows(
            "SELECT sku, group_key FROM sku_groups WHERE shop=? AND group_key IS NOT NULL", (shop,))}
        rows = db.tuples("""SELECT sku, created_at, date_msk, quantity q, price, customer_price cp FROM hist_posting_item
                          WHERE shop=? AND scheme='FBO' AND COALESCE(status,'') NOT LIKE 'cancelled%'
                          AND created_at IS NOT NULL""", (shop,))
        items = []
        for sku, created, day, q, price, cp in rows:
            t = ts(created)
            if t is not None:
                items.append((t, sku, float(q or 1), price or 0, cp or 0, day))
        items.sort()
        self.items = items
        self.by = {}
        for i, it in enumerate(items):
            if i % 1024 == 0:
                db.checkpoint()
            for k in (("sku", it[1]), ("group", self.groups.get(it[1])), ("shop", "")):
                if k[1] is None:
                    continue
                lst = self.by.setdefault(k, ([], []))
                lst[0].append(it[0])
                lst[1].append(it)
        self.last = items[-1][0] if items else None

    def window(self, scope, key, t0, t1):
        lst = self.by.get((scope, key))
        if not lst:
            return []
        a = bisect.bisect_left(lst[0], t0)
        b = bisect.bisect_left(lst[0], t1)
        return lst[1][a:b]

    def first_near(self, sku, t0, t1, value, tol, field=3):
        """Первый заказ SKU в (t0, t1], у которого цена (field=3) или оплачено (4) близко к value."""
        for it in self.window("sku", sku, t0 + 0.001, t1 + 0.001):
            if it[field] and value and abs(it[field] / value - 1) <= tol:
                return it[0]
        return None


def _stats(items):
    q = sum(i[2] for i in items)
    ps = sum(i[3] * i[2] for i in items if i[3])
    pq = sum(i[2] for i in items if i[3])
    cs = sum(i[4] * i[2] for i in items if i[4] and i[3])
    cb = sum(i[3] * i[2] for i in items if i[4] and i[3])
    cq = sum(i[2] for i in items if i[4] and i[3])
    return {"q": q, "seller": ps / pq if pq else None, "buyer": cs / cq if cq else None,
            "disc": (1 - cs / cb) * 100 if cb else None}


# ---------------- поиск событий ----------------

class _Found:
    def __init__(self, shop, orders):
        self.shop = shop
        self.o = orders
        self.rows = {}
        self.offers = {r["sku"]: r["offer_id"] for r in db.rows(
            "SELECT sku, offer_id FROM dim_sku WHERE shop=?", (shop,))}

    def add(self, typ, key_extra, t, title, old=None, new=None, sku=None, scope="sku", cluster=None,
            change=None, precision="snapshot", detail=None, key_time=None, group_key=None, value_source=None):
        key = "%s:%s:%s:%s" % (typ, sku if sku is not None else "", key_extra or "", key_time or iso(t))
        if group_key is None and sku is not None:
            group_key = self.o.groups.get(sku)
        self.rows[key] = {
            "shop": self.shop, "event_key": key, "at": iso(t), "at_msk": msk(t), "date_msk": msk(t)[:10],
            "scope": scope, "sku": sku, "offer_id": self.offers.get(sku) if sku is not None else None,
            "group_key": group_key, "cluster": cluster,
            "type": typ, "title": title, "old_value": _txt(old), "new_value": _txt(new), "change_pct": rnd(change, 1), "source": "auto",
            "precision": precision, "detail": detail, "value_source": value_source}


def _txt(v):
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v)


def _levels(days, pct):
    """[(дата, значение)] по дням → [(дата, было, стало)]: уровень меняется, если сдвиг ≥ pct %
    и следующий день (если есть) подтверждает новый уровень — разовый выброс событием не считается."""
    out = []
    if not days:
        return out
    cur = days[0][1]
    for i in range(1, len(days)):
        d, v = days[i]
        if not cur or not v:
            continue
        if abs(v / cur - 1) * 100 >= pct:
            nxt = days[i + 1][1] if i + 1 < len(days) else None
            # следующий день должен подтвердить новый уровень (или уйти ещё дальше в ту же сторону)
            if nxt is not None and abs(nxt / v - 1) * 100 >= pct / 2 and (nxt - v) * (v - cur) <= 0:
                continue
            out.append((d, cur, v))
            cur = v
    return out


def _by_day(items, field):
    days = {}
    for it in items:
        if it[field] and it[3]:
            days.setdefault(it[5], []).extend([it[field]] * max(1, int(round(it[2]))))
    return sorted((d, median(v)) for d, v in days.items() if d)


def detect_prices(f, cfg):
    shop, o = f.shop, f.o
    pct, bpct = float(cfg["event_price_pct"]), float(cfg["event_buyer_pct"])
    def snapshots():
        remaining = {it[1] for it in o.items}
        rows = db.stream("""SELECT sku, snapshot_at, marketing_seller_price m, price p, auto_action_enabled a,
                                   color_index c FROM snap_price WHERE shop=? AND sku IS NOT NULL
                            ORDER BY sku, snapshot_at""", (shop,))
        for sku, group in groupby(rows, lambda r: r["sku"]):
            remaining.discard(sku)
            yield sku, list(group)
        for sku in remaining:
            yield sku, []

    for sku, sn in snapshots():
        db.checkpoint()
        # Одно поле на весь товар, чтобы пропуск цены с акциями не давал ложное событие.
        field = "m" if any(r["m"] is not None for r in sn) else "p"
        for r in sn:
            r["v"] = r[field]
        seller_days = set()
        items = o.window("sku", sku, 0, 1e12)
        first_snap = msk(ts(sn[0]["snapshot_at"]))[:10] if sn else "9999"
        # цена продавца по заказам — за дни, когда снимков цен ещё не было
        days = [x for x in _by_day(items, 3) if x[0] < first_snap]
        for d, a, b in _levels(days, pct):
            t0 = msk_to_ts(d)
            t = o.first_near(sku, t0 - 1, t0 + 86400, b, pct / 200) or t0
            f.add("seller_price", "orders", t, "Цена продавца %.0f → %.0f ₽ (по заказам)" % (a, b),
                  rnd(a), rnd(b), sku, change=_pct(a, b), precision="order" if t != t0 else "day",
                  key_time=d, value_source="order_item_price")
            seller_days.add((sku, d))
        # цена продавца, автоприменение, индекс цены — по снимкам
        cur = prev = None
        src = "cabinet_marketing_seller_price" if field == "m" else "cabinet_price"
        for r in sn:
            v = r["v"]
            moved = cur and v and abs(v / cur - 1) * 100 >= pct
            # время снимка разбираем, только если что-то изменилось: снимков сотни тысяч, перемен — единицы
            if prev is not None and (moved or r["a"] != prev["a"] or r["c"] != prev["c"]):
                t1, tp = ts(r["snapshot_at"]), ts(prev["snapshot_at"])
                if moved:
                    t = o.first_near(sku, tp, t1, v, pct / 200)
                    f.add("seller_price", "snap", t or t1, "Цена продавца %.0f → %.0f ₽" % (cur, v),
                          rnd(cur), rnd(v), sku, change=_pct(cur, v), precision="order" if t else "snapshot",
                          key_time=r["snapshot_at"], value_source=src)
                    seller_days.add((sku, msk(t or t1)[:10]))
                    cur = v
                if r["a"] is not None and prev["a"] is not None and r["a"] != prev["a"]:
                    f.add("auto_action", "", t1, "Автоприменение акций " + ("включено" if r["a"] else "выключено"),
                          "вкл" if prev["a"] else "выкл", "вкл" if r["a"] else "выкл", sku)
                if r["c"] and prev["c"] and r["c"] != prev["c"]:
                    a, b = (COLORS.get(str(x).replace("COLOR_INDEX_", ""), x) for x in (prev["c"], r["c"]))
                    f.add("price_index", "", t1, "Индекс цены: %s → %s" % (a, b), a, b, sku)
            if cur is None and r["v"]:
                cur = r["v"]
            prev = r
        # цена для покупателя (оплачено) по заказам
        for d, a, b in _levels(_by_day(items, 4), bpct):
            if (sku, d) in seller_days:
                continue            # цену поменял продавец — это его событие
            t0 = msk_to_ts(d)
            t = o.first_near(sku, t0 - 1, t0 + 86400, b, bpct / 200, field=4) or t0
            f.add("buyer_price", "", t, "Цена для покупателя %.0f → %.0f ₽" % (a, b),
                  rnd(a), rnd(b), sku, change=_pct(a, b), precision="order" if t != t0 else "day", key_time=d,
                  value_source="order_customer_price")


def _consecutive(rows, col="date_msk"):
    """На входе ORDER BY date_msk, в памяти остаётся один день."""
    for day, group in groupby(rows, itemgetter(col)):
        db.checkpoint()
        yield day, list(group)


def detect_actions(f):
    titles = {r["action_id"]: r["title"] for r in db.rows(
        "SELECT action_id, title FROM snap_action WHERE shop=? ORDER BY date_msk", (f.shop,))}
    rows = db.stream("""SELECT date_msk, action_id, sku, collected_at FROM snap_action_product
                        WHERE shop=? AND sku IS NOT NULL ORDER BY date_msk""",
                   (f.shop,))
    days = _consecutive(rows)
    prev = None
    for d, lst in days:
        cur = {}
        for r in lst:
            cur.setdefault(r["sku"], set()).add(r["action_id"])
        t = min(ts(s) or msk_to_ts(d) for s in {r["collected_at"] for r in lst})
        if prev is not None and len(cur) >= len(prev) * 0.3:
            for sku in set(cur) | set(prev):
                for aid in cur.get(sku, set()) - prev.get(sku, set()):
                    f.add("action_in", aid, t, "Вошёл в акцию «%s»" % (titles.get(aid) or aid), None,
                          titles.get(aid) or aid, sku, precision="day", key_time=d)
                for aid in prev.get(sku, set()) - cur.get(sku, set()):
                    f.add("action_out", aid, t, "Вышел из акции «%s»" % (titles.get(aid) or aid),
                          titles.get(aid) or aid, None, sku, precision="day", key_time=d)
        prev = cur


def detect_stock(f, cfg):
    o = f.o
    rows = db.tuples("""SELECT date_msk, sku, cluster_name, SUM(available) a, MIN(snapshot_at) s
                      FROM snap_stock_cluster WHERE shop=? GROUP BY date_msk, sku, cluster_name ORDER BY date_msk""", (f.shop,))
    days = _consecutive(rows, 0)
    # средние продажи в день за 14 дней до даты
    sold, first = {}, {}
    for it in o.items:
        by = sold.get(it[1])
        if by is None:
            by = sold[it[1]] = {}
            first[it[1]] = it[5]
        by[it[5]] = by.get(it[5], 0) + it[2]
    low_days = float(cfg["stock_low_days"])
    prev, prev_low = None, {}
    for d, lst in days:
        cur, tot = {}, {}
        t = min(ts(s) or msk_to_ts(d) for s in {r[4] for r in lst})
        for _, sku, cl, a, _ in lst:
            by = cur.get(sku)
            if by is None:
                by = cur[sku] = {}
            by[cl or "?"] = a or 0
            tot[sku] = tot.get(sku, 0) + (a or 0)
        if prev is not None and len(cur) < len(prev) * 0.5:
            continue                  # снимок неполный (сбор прервался) — сравнивать не с чем
        d0 = date.fromisoformat(d)
        back = [(d0 - timedelta(days=k)).isoformat() for k in range(1, 15)]
        for sku in set(cur) | set(prev or {}):
            if prev is not None:
                a, b = prev.get(sku, {}), cur.get(sku, {})
                on, was = {x for x, v in b.items() if v > 0}, {x for x, v in a.items() if v > 0}
                for cl in on ^ was:
                    if cl in on:
                        f.add("cluster_in", cl, t, "Появился в кластере %s (%d шт)" % (cl, b[cl]), 0, b[cl], sku,
                              cluster=cl, key_time=d)
                    else:
                        f.add("cluster_out", cl, t, "Закончился в кластере %s" % cl, a[cl], 0, sku,
                              cluster=cl, key_time=d)
            # средние продажи за 14 дней до даты (у нового товара — за дни с первой продажи, если их ≥ 3)
            span = min(14, (d0 - date.fromisoformat(first[sku])).days) if sku in first else 0
            by = sold.get(sku) or {}
            avg = sum(by.get(x, 0) for x in back[:span]) / span if span >= 3 else 0
            left = tot.get(sku, 0) / avg if avg > 0 else None
            low = left is not None and left < low_days
            if low and prev is not None and not prev_low.get(sku):
                f.add("stock_low", "", t, "Мало остатка: %d шт — на %.1f дн. продаж" % (tot.get(sku, 0), left),
                      None, "%.1f дн." % left, sku, detail="Продажи в среднем %.1f шт/день за %d дн." % (avg, span),
                      key_time=d)
            prev_low[sku] = low
        prev = cur


def detect_ads(f):
    rows = db.stream("""SELECT date_msk, campaign_id, title, state, strategy, daily_budget, weekly_budget, budget,
                             collected_at FROM ad_campaigns WHERE shop=? ORDER BY date_msk""", (f.shop,))
    last = {}
    states = {"CAMPAIGN_STATE_RUNNING": "работает", "CAMPAIGN_STATE_STOPPED": "остановлена",
              "CAMPAIGN_STATE_INACTIVE": "не активна", "CAMPAIGN_STATE_ARCHIVED": "в архиве",
              "CAMPAIGN_STATE_PLANNED": "запланирована", "CAMPAIGN_STATE_FINISHED": "закончилась"}
    names = {"state": "статус", "strategy": "стратегия", "daily_budget": "дневной бюджет",
             "weekly_budget": "недельный бюджет", "budget": "бюджет"}
    for r in rows:
        p = last.get(r["campaign_id"])
        if p is not None:
            t = msk_to_ts(r["date_msk"])
            for k in names:
                if (p[k] or None) != (r[k] or None) and not (p[k] is None and k != "state"):
                    a, b = (states.get(x, x) if k == "state" else x for x in (p[k], r[k]))
                    f.add("ad_campaign", "%s:%s" % (r["campaign_id"], k), t,
                          "Кампания «%s»: %s %s → %s" % (r["title"] or r["campaign_id"], names[k], a, b),
                          a, b, scope="shop", precision="day", key_time=r["date_msk"])
        last[r["campaign_id"]] = r
    # ставки по товарам (снимок раз в день)
    bids = db.stream("""SELECT campaign_id, sku, snapshot_at, bid_changed_at, payment, bid, enabled, target_cir
                        FROM snap_ad_bid WHERE shop=? ORDER BY snapshot_at""", (f.shop,))
    last = {}
    for r in bids:
        k = (r["campaign_id"], r["sku"])
        p = last.get(k)
        last[k] = r
        if p is None:
            continue
        if (p["bid"], p["enabled"], p["target_cir"]) == (r["bid"], r["enabled"], r["target_cir"]):
            continue
        t1, tp = ts(r["snapshot_at"]), ts(p["snapshot_at"])
        t = t1
        prec = "snapshot"
        ch = ts(r.get("bid_changed_at"))
        if ch and tp < ch <= t1:
            t, prec = ch, "exact"
        kind = "оплата за заказ" if r["payment"] == "CPO" else "оплата за клик"
        unit = "%" if r["payment"] == "CPO" else " ₽"
        if p["bid"] is not None and r["bid"] is not None and abs(p["bid"] - r["bid"]) >= 0.005:
            f.add("ad_bid", r["campaign_id"], t, "Ставка (%s): %g%s → %g%s" % (kind, p["bid"], unit, r["bid"], unit),
                  p["bid"], r["bid"], r["sku"], change=_pct(p["bid"], r["bid"]), precision=prec,
                  detail=_drr_note(f.shop, r["sku"], msk(t)[:10]), key_time=r["snapshot_at"])
        if p["enabled"] is not None and r["enabled"] is not None and p["enabled"] != r["enabled"]:
            f.add("ad_bid", r["campaign_id"] + ":on", t1, "Продвижение (%s) %s" % (
                  kind, "включено" if r["enabled"] else "выключено"), p["enabled"], r["enabled"], r["sku"],
                  key_time=r["snapshot_at"])
        if (p["target_cir"] or None) != (r["target_cir"] or None) and p["target_cir"] is not None:
            f.add("ad_bid", r["campaign_id"] + ":cir", t1, "Целевой ДРР кампании %s: %s%% → %s%%" % (
                  r["campaign_id"], p["target_cir"], r["target_cir"]), p["target_cir"], r["target_cir"], r["sku"],
                  key_time=r["snapshot_at"])


def detect_competitor_price(f, cfg):
    """Медиана цен конкурентов группы на WB изменилась больше чем на event_competitor_pct % к прошлому дню
    (к предыдущему дню, за который есть цены)."""
    from . import competitors
    pct = float(cfg.get("event_competitor_pct") or 5)
    by = {}
    for (g, d), st in competitors.daily_stats(f.shop).items():
        by.setdefault(g, []).append((d, st))
    for g, days in by.items():
        days.sort(key=lambda x: x[0])
        for (d0, a), (d1, b) in zip(days, days[1:]):
            ch = _pct(a["median"], b["median"])
            if ch is None or abs(ch) < pct:
                continue
            t = ts(b["at"]) or msk_to_ts(d1)
            f.add("competitor_price", g, t, "Конкуренты WB: медиана %.0f → %.0f ₽ (%+.1f%%)" % (a["median"], b["median"], ch),
                  rnd(a["median"]), rnd(b["median"]), scope="group", group_key=g, change=ch, precision="day",
                  key_time=d1, detail="Конкурентов с ценой: %d → %d; минимум %.0f → %.0f ₽; сравнение с %s" % (
                      a["count"], b["count"], a["min"], b["min"], d0))


def detect_competitor_stock(f):
    """Конкурент WB группы пропал из наличия или появился — по последнему снимку дня к предыдущему дню со снимком
    этого конкурента (status=ok). Время — снимок дня, точность — день."""
    from . import competitors
    by = {}
    for (g, d), arts in competitors.stock_by_day(f.shop).items():
        for art, v in arts.items():
            by.setdefault((g, art), []).append((d, v))
    names = {(r["group_key"], r["article"]): r["note"] for r in db.rows(
        "SELECT group_key, article, note FROM dim_competitor WHERE shop=? AND marketplace='wb'", (f.shop,))}
    for (g, art), days in by.items():
        days.sort()
        for (d0, a), (d1, b) in zip(days, days[1:]):
            if a == b:
                continue
            who = "WB %s" % art + (" (%s)" % names[(g, art)] if names.get((g, art)) else "")
            f.add("competitor_stock", "%s:%s" % (g, art), msk_to_ts(d1),
                  "Конкурент %s %s" % (who, "появился в наличии" if b else "пропал из наличия"),
                  "в наличии" if a else "нет", "в наличии" if b else "нет", scope="group", group_key=g,
                  precision="day", key_time=d1, detail="Сравнение со снимком %s" % d0)


def _drr_note(shop, sku, d):
    """ДРР товара за 7 дней до и 7 дней после даты (по витрине)."""
    d0 = date.fromisoformat(d)
    out = []
    for name, a, b in (("до", d0 - timedelta(days=7), d0 - timedelta(days=1)),
                       ("после", d0 + timedelta(days=1), d0 + timedelta(days=7))):
        r = db.rows("""SELECT SUM(ads_expense) e, SUM(orders_sum) s FROM mart_daily_sku
                       WHERE shop=? AND sku=? AND date_msk BETWEEN ? AND ?""", (shop, sku, a.isoformat(), b.isoformat()))
        if r and r[0]["s"]:
            out.append("ДРР 7 дн. %s: %.1f%%" % (name, (r[0]["e"] or 0) / r[0]["s"] * 100))
    return "; ".join(out) or None


# ---------------- окна «до/после» ----------------

def windows_for(o, ev, hours, now=None, stats=None):
    t = ts(ev["at"])
    now = now or config.now_utc().timestamp()
    out = []
    scope = ev.get("scope") or "sku"
    key = ev["sku"] if scope == "sku" else ev.get("group_key") if scope == "group" else ""
    for n in hours:
        k = max(1, math.ceil(n / 24))
        a0, a1 = t, t + n * 3600
        b0 = t - k * 86400
        b1 = b0 + n * 3600
        row = {"shop": ev["shop"], "event_key": ev["event_key"], "hours": n, "type": ev["type"], "scope": scope,
               "sku": ev.get("sku"), "group_key": ev.get("group_key"), "date_msk": ev["date_msk"],
               "before_from": iso(b0), "before_to": iso(b1), "after_from": iso(a0), "after_to": iso(a1),
               "complete": 1 if a1 <= now else 0}
        if key is None:
            out.append(row)
            continue
        if stats is None:
            bf, af = _stats(o.window(scope, key, b0, b1)), _stats(o.window(scope, key, a0, a1))
        else:
            bf, af = stats(scope, key, b0, b1), stats(scope, key, a0, a1)
        row.update(orders_before=bf["q"], orders_after=af["q"], orders_change_pct=rnd(_pct(bf["q"], af["q"]), 1),
                   seller_price_before=rnd(bf["seller"]), seller_price_after=rnd(af["seller"]),
                   buyer_price_before=rnd(bf["buyer"]), buyer_price_after=rnd(af["buyer"]),
                   ozon_disc_before=rnd(bf["disc"]), ozon_disc_after=rnd(af["disc"]),
                   ozon_disc_change=rnd(af["disc"] - bf["disc"]) if None not in (af["disc"], bf["disc"]) else None)
        g = o.groups.get(ev.get("sku")) if scope == "sku" else None
        if g is not None:
            if stats is None:
                gb = sum(i[2] for i in o.window("group", g, b0, b1))
                ga = sum(i[2] for i in o.window("group", g, a0, a1))
            else:
                gb = stats("quantity", g, b0, b1)
                ga = stats("quantity", g, a0, a1)
            row.update(group_share_before=rnd(bf["q"] / gb * 100, 1) if gb else None,
                       group_share_after=rnd(af["q"] / ga * 100, 1) if ga else None)
        out.append(row)
    return out


def refresh_windows(shop, keys=None, orders=None):
    cfg = config.settings()
    hours = cfg["event_windows_hours"]
    o = orders or Orders(shop)
    from functools import lru_cache

    @lru_cache(maxsize=2048)
    def stats(scope, key, start, end):
        if scope == "quantity":
            return sum(i[2] for i in o.window("group", key, start, end))
        return _stats(o.window(scope, key, start, end))

    def pages():
        # Завершаем чтение до записи окон, чтобы не держать снимок WAL.
        last = ""
        while True:
            batch = db.rows("""SELECT event_key, shop, at, type, scope, sku, group_key, date_msk
                               FROM events WHERE shop=? AND event_key>? ORDER BY event_key LIMIT 500""",
                            (shop, last))
            if not batch:
                return
            yield from batch
            last = batch[-1]["event_key"]

    if keys is None:
        evs = pages()
    else:
        evs = (r for key in set(keys) for r in db.rows(
            "SELECT * FROM events WHERE shop=? AND event_key=?", (shop, key)))
    rows = []
    saved = 0
    for e in evs:
        db.checkpoint()
        rows.extend(windows_for(o, e, hours, stats=stats))
        if len(rows) >= 2000:
            saved += len(rows)
            _write("event_windows", rows)
            rows.clear()
    c = db.connect()
    if keys is None:
        c.execute("DELETE FROM event_windows WHERE shop=? AND (hours NOT IN (%s) OR event_key NOT IN "
                  "(SELECT event_key FROM events WHERE shop=?))" % ",".join("?" * len(hours)),
                  [shop] + list(hours) + [shop])
    _write("event_windows", rows)
    return saved + len(rows)


# ---------------- пересчёт ----------------

def _write(table, rows):
    """Записать только новые и изменившиеся строки: журнал пересчитывается каждый час целиком, а меняются в нём
    единицы — остальное диск зря не нагружает. Незаполненное поле стирает прошлое значение, как и при полной записи."""
    if not rows:
        return
    key = [k for k in db.TABLE_BY_NAME[table]["key"] if k != "shop"]
    cols = key + sorted({n for r in rows for n in r} - set(key) - {"collected_at"})
    part = [tuple([r.get(n) for n in cols]) for r in rows]
    ids = sorted({x[0] for x in part})
    old = set()
    for i in range(0, len(ids), 500):
        ask = ids[i:i + 500]
        old.update(db.tuples("SELECT %s FROM %s WHERE shop=? AND event_key IN (%s)" % (
            ", ".join(cols), table, ",".join("?" * len(ask))), [rows[0]["shop"]] + ask))
    db.upsert(table, [dict(zip(cols, x)) for x in part if x not in old])


def rebuild(shop):
    """Найти авто-события магазина заново, удалить исчезнувшие, посчитать окна. → число событий."""
    cfg = config.settings()
    o = Orders(shop)
    f = _Found(shop, o)
    for fn in (lambda: detect_prices(f, cfg), lambda: detect_actions(f), lambda: detect_stock(f, cfg),
               lambda: detect_ads(f), lambda: detect_competitor_price(f, cfg), lambda: detect_competitor_stock(f)):
        db.checkpoint()
        try:
            fn()
        except Exception:
            db.checkpoint()
            log.exception("%s: часть журнала событий не посчиталась", shop)
    db.checkpoint()
    new = list(f.rows.values())
    old = {r["event_key"] for r in db.rows("SELECT event_key FROM events WHERE shop=? AND source='auto'", (shop,))}
    gone = list(old - set(f.rows))
    c = db.connect()
    for i in range(0, len(gone), 500):
        part = gone[i:i + 500]
        c.execute("DELETE FROM events WHERE shop=? AND source='auto' AND event_key IN (%s)" % ",".join("?" * len(part)),
                  [shop] + part)
    for i in range(0, len(new), 2000):
        _write("events", new[i:i + 2000])
    refresh_windows(shop, orders=o)
    log.info("%s: журнал событий — %d авто-событий", shop, len(new))
    return len(new)


# ---------------- ручные события и выборка для интерфейса ----------------

def validated_action(b):
    b = dict(b)
    typ = b.get("type")
    limits = {"installment_on": (0, 100), "bid_manual": (0, math.inf),
              "review_score": (1, 5), "review_count": (0, math.inf)}
    if typ in limits:
        lo, hi = limits[typ]
        for key in ("new_value", "old_value"):
            raw = b.get(key)
            if typ == "installment_on" and (key == "old_value" or raw in (None, "")):
                continue  # неизвестная стоимость не означает бесплатную рассрочку
            try:
                v = float(str(raw).strip().replace(",", "."))
                if not math.isfinite(v) or not lo <= v <= hi or (typ == "review_count" and not v.is_integer()):
                    raise ValueError
            except ValueError:
                raise ValueError("Проверьте значения «Было» и «Стало» для события " + MANUAL_TYPES[typ]) from None
            b[key] = str(v)
    return b


def save_manual(b):
    shop = b["shop"]
    key = b.get("event_key")
    if key and not key.startswith("m:"):
        # у авто-события можно поменять только комментарий
        db.update("events", {"shop": shop, "event_key": key}, {"comment": b.get("comment") or None})
        return key
    typ = b.get("type") or "other"
    if typ not in MANUAL_TYPES:
        raise ValueError("Тип ручного события: " + ", ".join(MANUAL_TYPES))
    b = validated_action(b)
    t = msk_to_ts(b["at_msk"])
    scope = b.get("scope") or ("sku" if b.get("sku") else "group" if b.get("group_key") else "shop")
    sku = int(b["sku"]) if scope == "sku" and str(b.get("sku") or "").strip() else None
    if scope == "sku" and sku is None:
        raise ValueError("Укажите SKU")
    group = b.get("group_key") or None
    if sku is not None:
        g = db.rows("SELECT group_key FROM sku_groups WHERE shop=? AND sku=?", (shop, sku))
        group = g[0]["group_key"] if g else group
    if scope == "group" and not group:
        raise ValueError("Укажите группу")
    off = db.rows("SELECT offer_id FROM dim_sku WHERE shop=? AND sku=?", (shop, sku)) if sku else []
    if not key:
        key = "m:%d" % int(config.now_utc().timestamp() * 1000)
    exp = {}
    if typ == "experiment":
        exp = _experiment(shop, b)
    title = (b.get("title") or "").strip() or MANUAL_TYPES[typ] + (" — " + b["cluster"] if b.get("cluster") else "")
    if typ == "experiment" and not (b.get("title") or "").strip():
        title = "Эксперимент: " + ", ".join(EXP_CHANGES[x] for x in exp["exp_change"].split(","))
    db.upsert("events", [{
        "shop": shop, "event_key": key, "at": iso(t), "at_msk": msk(t), "date_msk": msk(t)[:10], "scope": scope,
        "sku": sku, "offer_id": off[0]["offer_id"] if off else None, "group_key": group,
        "cluster": b.get("cluster") or None, "type": typ, "title": title,
        "old_value": b.get("old_value") or None, "new_value": b.get("new_value") or None, "change_pct": None,
        "source": "manual", "precision": "exact", "detail": exp.get("detail"), "comment": b.get("comment") or None,
        "exp_change": exp.get("exp_change"), "exp_goal": exp.get("exp_goal"), "control_sku": exp.get("control_sku")}])
    refresh_windows(shop, [key])
    return key


def _experiment(shop, b):
    """Поля эксперимента: что менялось (обязательно), зачем, контрольный SKU (необязательно)."""
    ch = b.get("exp_change") or []
    if isinstance(ch, str):
        ch = ch.replace(";", ",").split(",")
    ch = [x.strip() for x in ch if x and x.strip()]
    bad = [x for x in ch if x not in EXP_CHANGES]
    if bad or not ch:
        raise ValueError("Эксперимент: что менялось — " + ", ".join("%s (%s)" % kv for kv in EXP_CHANGES.items()))
    ctl = str(b.get("control_sku") or "").strip()
    if ctl and not ctl.isdigit():
        raise ValueError("Контрольный SKU — число")
    ctl = int(ctl) if ctl else None
    goal = (b.get("exp_goal") or "").strip() or None
    detail = "; ".join(x for x in ("Зачем: " + goal if goal else "", "контроль: SKU %s" % ctl if ctl else "") if x)
    return {"exp_change": ",".join(x for x in EXP_CHANGES if x in ch), "exp_goal": goal, "control_sku": ctl,
            "detail": detail or None}


def delete_manual(shop, key):
    if not str(key).startswith("m:"):
        raise ValueError("Удалить можно только ручное событие")
    c = db.connect()
    c.execute("DELETE FROM events WHERE shop=? AND event_key=?", (shop, key))
    c.execute("DELETE FROM event_windows WHERE shop=? AND event_key=?", (shop, key))


def listing(b):
    hours = int(b.get("hours") or config.settings()["event_windows_hours"][0])
    where, args = ["1=1"], [hours]
    for k, col in (("shop", "e.shop"), ("source", "e.source")):
        if b.get(k):
            where.append(col + "=?")
            args.append(b[k])
    if b.get("types"):
        where.append("e.type IN (%s)" % ",".join("?" * len(b["types"])))
        args.extend(b["types"])
    if b.get("from"):
        where.append("e.date_msk >= ?")
        args.append(b["from"])
    if b.get("to"):
        where.append("e.date_msk <= ?")
        args.append(b["to"])
    if b.get("q"):
        q = "%" + str(b["q"]).strip() + "%"
        where.append("(CAST(e.sku AS TEXT) LIKE ? OR e.offer_id LIKE ? OR e.group_key LIKE ? OR e.title LIKE ?)")
        args.extend([q] * 4)
    limit = min(int(b.get("limit") or 1000), 5000)
    rows = db.rows("""SELECT e.*, w.complete, w.orders_before, w.orders_after, w.orders_change_pct,
                             w.seller_price_before, w.seller_price_after, w.buyer_price_before, w.buyer_price_after,
                             w.ozon_disc_before, w.ozon_disc_after, w.ozon_disc_change,
                             w.group_share_before, w.group_share_after
                      FROM events e LEFT JOIN event_windows w
                        ON w.shop=e.shop AND w.event_key=e.event_key AND w.hours=?
                      WHERE %s ORDER BY e.at DESC LIMIT %d""" % (" AND ".join(where), limit), args)
    return {"events": rows, "types": TYPES, "manual_types": MANUAL_TYPES, "exp_changes": EXP_CHANGES,
            "hours": config.settings()["event_windows_hours"], "hours_selected": hours}
