"""От чего зависит скидка Озона — разовое исследование по собранной базе.

    python -m ozondata.study                    отчёт на экран и архивом в exports/ («Данные» → «Выгрузки»)
    python -m ozondata.study --db ozon.db --no-save

Файл самостоятельный: других модулей программы не импортирует, поэтому работает и так:
    docker exec -i ozon_data python - < study.py

База открывается только для чтения, к Озону запросов нет. В отчёте нет названий магазинов, SKU, выручки и ключей:
магазины — «магазин 1, 2», партии — номерами.

Как считается (подробно — в самом отчёте):
  скидка дня  — 1 − Σ оплачено / Σ цена продавца по штукам FBO без отмен, с поправкой на карту Ozon Банка и Premium;
  влияние     — изменение скидки товара после события минус изменение у похожих товаров магазина без события;
                у партий сначала вычитается обычная скидка этого дня жизни по ДРУГИМ партиям;
  надёжность  — независимым наблюдением считается неделя, а не товар; поправка на число проверок (Бенджамини —
                Хохберг); та же процедура на случайно сдвинутых датах показывает, сколько находок даёт чистая случайность.
"""
import argparse
import math
import os
import random
import re
import sqlite3
import sys
import time
import traceback
import zipfile
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import median

MSK = timezone(timedelta(hours=3))
PRE = (-3, -1)                       # окно «до»
LATE, EARLY = (-2, -1), (-6, -3)     # менялась ли скидка до события сама: два последних дня против четырёх раньше
WINDOWS = ((0, 0), (1, 3), (4, 7), (8, 14))
MIN_UNITS = 3                        # оплаченных штук в окне
MIN_CONTROLS = 3                     # товаров для сравнения
MIN_WEEKS = 6                        # недель с событиями, чтобы делать вывод
QUIET = 7                            # повтор того же события ближе — не новое событие
KNOWN = .5                           # доля штук с известной оплатой, иначе день не берётся
BATCH = r"карт\w* памят|флеш|usb.?накопит|флэш|повербанк|power ?bank|внешн\w* аккум|micro ?sd"
CURVE_DAYS = 45
SEED = 20261222


# ---------------- мелочи ----------------

def log(*a):
    print(*a, file=sys.stderr, flush=True)


def num(v):
    try:
        v = float(v)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def day(s):
    try:
        return date.fromisoformat(str(s)[:10]).toordinal()
    except ValueError:
        return None


def iso(d):
    return date.fromordinal(d).isoformat()


def mean(v):
    return sum(v) / len(v) if v else None


def sd(v):
    if len(v) < 2:
        return None
    m = mean(v)
    return math.sqrt(sum((x - m) ** 2 for x in v) / (len(v) - 1))


def quant(v, p):
    v = sorted(v)
    if not v:
        return None
    i = p * (len(v) - 1)
    a = int(i)
    return v[a] + (v[min(a + 1, len(v) - 1)] - v[a]) * (i - a)


def fmt(v, n=1, sign=False):
    if v is None:
        return "—"
    s = ("%+.*f" if sign else "%.*f") % (n, v)
    if float(s) == 0:
        s = "%.*f" % (n, 0)
    return s.replace(".", ",").replace("-", "−")


def table(head, rows):
    return ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)] + \
           ["| " + " | ".join(str(x) for x in r) + " |" for r in rows] + [""]


T975 = (None, 12.71, 4.30, 3.18, 2.78, 2.57, 2.45, 2.36, 2.31, 2.26, 2.23, 2.20, 2.18, 2.16, 2.14, 2.13, 2.12, 2.11,
        2.10, 2.09, 2.09, 2.08, 2.07, 2.07, 2.06, 2.06, 2.06, 2.05, 2.05, 2.05)


def half_width(v):
    """Половина 95-процентного интервала среднего."""
    if len(v) < 2:
        return None
    k = len(v) - 1
    return (T975[k] if k < len(T975) else 1.98) * sd(v) / math.sqrt(len(v))


def sign_test(v, rnd, n=4000):
    """Вероятность получить такое среднее случайно: знаки недель меняются наугад."""
    v = [x for x in v if x is not None]
    if len(v) < 2:
        return None
    obs = abs(sum(v)) - 1e-9
    if len(v) <= 12:
        total = 1 << len(v)
        hit = sum(abs(sum(x if m >> i & 1 else -x for i, x in enumerate(v))) >= obs for m in range(total))
        return hit / total
    hit = sum(abs(sum(x if rnd.random() < .5 else -x for x in v)) >= obs for _ in range(n))
    return (hit + 1) / (n + 1)


def bh(ps):
    """Поправка Бенджамини — Хохберга: p → q (доля ложных находок)."""
    idx = sorted((i for i, p in enumerate(ps) if p is not None), key=lambda i: ps[i])
    out, best = [None] * len(ps), 1.0
    for rank in range(len(idx), 0, -1):
        i = idx[rank - 1]
        best = min(best, ps[i] * len(idx) / rank)
        out[i] = best
    return out


def ranks(v):
    order = sorted(range(len(v)), key=lambda i: v[i])
    out, i = [0.0] * len(v), 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
            j += 1
        for k in range(i, j + 1):
            out[order[k]] = (i + j) / 2
        i = j + 1
    return out


def corr(a, b):
    ma, mb = mean(a), mean(b)
    va, vb = sum((x - ma) ** 2 for x in a), sum((x - mb) ** 2 for x in b)
    if va <= 1e-12 or vb <= 1e-12:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb)


# ---------------- чтение ----------------

class Data:
    """Всё нужное из базы в памяти; соединение сразу закрывается, чтобы не мешать сбору."""

    def __init__(self, path, today, batch_re=BATCH):
        self.today, self.batch_re = today, re.compile(batch_re, re.I)
        uri = "file:%s?mode=ro" % os.path.abspath(path).replace("?", "%3f").replace("#", "%23")
        self.c = sqlite3.connect(uri, uri=True, timeout=60)
        self.notes = []
        try:
            self.products()
            log("заказы…")
            self.orders()
            log("витрина…")
            self.mart()
            log("снимки цен…")
            self.snaps()
            self.events_()
        finally:
            self.c.close()

    def rows(self, tab, cols, where="1=1", args=(), order=""):
        """Строки таблицы; колонок или таблицы может не быть в старой базе — тогда пусто."""
        have = {r[1] for r in self.c.execute("PRAGMA table_info(%s)" % tab)}
        if not have:
            self.notes.append("нет таблицы %s" % tab)
            return iter(())
        names = [x if x in have else "NULL" for x in cols.split()]
        lost = [x for x in cols.split() if x not in have]
        if lost:
            self.notes.append("%s: нет колонок %s" % (tab, ", ".join(lost)))
        return self.c.execute("SELECT %s FROM %s WHERE %s %s" % (",".join(names), tab, where, order), args)

    def products(self):
        types = {(c, t): n for c, t, n in self.rows("dim_category", "description_category_id type_id type_name")}
        self.kind, self.type, self.group = {}, {}, {}
        for s, k, name, c, t in self.rows("dim_product", "shop sku name description_category_id type_id",
                                          "sku IS NOT NULL"):
            typ = types.get((c, t))
            # Тип товара главнее названия: «Камера с картой памяти» — не карта памяти.
            self.type[s, k] = typ or "тип неизвестен"
            self.kind[s, k] = bool(self.batch_re.search(typ or name or ""))
        for s, k, g in self.rows("sku_groups", "shop sku group_key", "group_key IS NOT NULL"):
            self.group[s, k] = str(g)
        self.start = {(s, str(g)): (day(d), day(f), num(p)) for s, g, d, f, p in
                      self.rows("discount_batch", "shop group_key start_date first_sale_date first_price")}

    def orders(self):
        """Скидка дня по товару. self.disc[(магазин, sku)][день] = (скидка %, штук)."""
        bank = {(s, p): (b, m) for s, p, b, m in
                self.rows("hist_posting", "shop posting_number is_ozon_bank is_premium", "scheme='FBO'")}
        lines, total = defaultdict(list), Counter()
        self.commission, self.price, self.buyer = {}, {}, {}
        com, names = defaultdict(list), {}
        for s, k, d, p, q, price, cp, cm, name, act in self.rows(
                "hist_posting_item", "shop sku date_msk posting_number quantity price customer_price "
                "commission_percent name actions",
                "scheme='FBO' AND sku IS NOT NULL AND COALESCE(status,'') NOT LIKE 'cancelled%'"):
            d, q, price, cp = day(d), num(q) or 1, num(price), num(cp)
            if d is None or d >= self.today or not price or price <= 0:
                continue
            names[s, k] = name
            total[(s, k), d] += q
            if cp and cp > 0:
                b, m = bank.get((s, p), (None, None))
                lines[(s, k), d].append((q, price, cp, b, m))
                if num(cm) is not None:
                    com[(s, k), d].append(abs(num(cm)))
        for u, name in names.items():       # товара нет в справочнике (архив) — вид по названию из заказа
            if u not in self.kind:
                self.type[u], self.kind[u] = "тип неизвестен", bool(self.batch_re.search(name or ""))
        self.gap = {}
        for title, i in (("bank", 3), ("premium", 4)):   # тот же товар и день: с признаком и без него
            diffs, w = [], []
            for v in lines.values():
                a = [(q, 100 * (1 - c / p)) for q, p, c, *f in v if f[i - 3] == 1]
                b = [(q, 100 * (1 - c / p)) for q, p, c, *f in v if f[i - 3] == 0]
                if a and b:
                    qa, qb = sum(x[0] for x in a), sum(x[0] for x in b)
                    diffs.append(sum(q * x for q, x in a) / qa - sum(q * x for q, x in b) / qb)
                    w.append(qa * qb / (qa + qb))
            est = sum(d * x for d, x in zip(diffs, w)) / sum(w) if len(diffs) >= 30 else 0.0
            self.gap[title] = (est, len(diffs))
        gb, gp = self.gap["bank"][0], self.gap["premium"][0]
        self.disc, self.raw, self.noise = defaultdict(dict), defaultdict(dict), {}
        skipped = 0
        for (u, d), v in lines.items():
            units = sum(x[0] for x in v)
            if units < KNOWN * total[u, d]:
                skipped += 1
                continue
            base = sum(x[0] * x[1] for x in v)
            raw = 100 * (1 - sum(x[0] * x[2] for x in v) / base)
            # приводим к покупателю без карты Ozon Банка и без Premium; признак неизвестен — без поправки
            adj = raw - sum(x[0] * ((gb if x[3] == 1 else 0) + (gp if x[4] == 1 else 0)) for x in v) / units
            self.disc[u][d], self.raw[u][d] = (adj, units), (raw, units)
            self.price.setdefault(u, {})[d] = base / units
            self.buyer.setdefault(u, {})[d] = sum(x[0] * x[2] for x in v) / units
            if (u, d) in com:
                self.commission[u, d] = median(com[u, d])
            if len(v) >= 2:
                each = [100 * (1 - x[2] / x[1]) - (gb if x[3] == 1 else 0) - (gp if x[4] == 1 else 0) for x in v]
                self.noise[u, d] = sd(each) ** 2 / len(each)
        self.units = total
        if skipped:
            self.notes.append("дней товара без известной оплаты у большей части штук (не взяты): %d" % skipped)
        for u in self.disc:                      # партия: старт по группе, без группы — первая продажа
            if self.kind.get(u):
                g = (u[0], self.group.get(u) or "sku%s" % u[1])
                self.group[u] = g[1]
                st = self.start.get(g)
                if not st or st[0] is None:
                    first = min(min(self.disc[x]) for x in self.disc if (x[0], self.group.get(x)) == g)
                    self.start[g] = (first, first, None)

    MART = ("seller_price_eod old_price_eod min_price_eod ads_expense stock_available stock_clusters ozon_actions "
            "boost_max elastic_boost action_units_share color_index_score_eod content_rating product_rating "
            "product_reviews hits_view conv_tocart position_category orders_all_qty orders_cancelled_qty comp_wb_median "
            "auto_action_enabled_eod seller_actions_count_eod shop_review_avg shop_localization shop_price_green "
            "local_index")

    def mart(self):
        self.m = defaultdict(dict)
        cols = self.MART.split()
        for s, k, d, *v in self.rows("mart_daily_sku", "shop sku date_msk " + self.MART):
            d = day(d)
            if d is not None and d < self.today:
                self.m[s, k][d] = {c: num(x) for c, x in zip(cols, v) if num(x) is not None}
        for u, days in self.disc.items():       # цена продавца по заказам: история длиннее, чем у снимков
            for d in days:
                self.m[u].setdefault(d, {})["price"] = self.price[u][d]
        for u, days in self.m.items():
            for r in days.values():
                if "price" not in r and r.get("seller_price_eod"):
                    r["price"] = r["seller_price_eod"]
                if r.get("price") and r.get("old_price_eod"):
                    r["old_ratio"] = r["old_price_eod"] / r["price"]

    def snaps(self):
        """Снимки каждые 3 часа: self.slots[u] = [(час от начала эпохи, скидка, цена продавца, цена покупателя, % Озона)]."""
        seller, self.rival = {}, []
        lowest = {}
        for s, slot, k, p, msp, low in self.rows("snap_price",
                                                 "shop slot sku price marketing_seller_price idx_ozon_min_price",
                                                 "sku IS NOT NULL"):
            seller[s, k, slot] = num(msp) or num(p)
            if num(low):
                lowest[s, k, slot] = num(low)
        self.slots = defaultdict(list)
        for s, slot, k, cp, p, pct in self.rows("snap_price_details", "shop slot sku customer_price price "
                                                "ozon_discount_percent", "sku IS NOT NULL", order="ORDER BY slot"):
            cp, sp = num(cp), seller.get((s, k, slot)) or num(p)
            try:
                t = int(datetime.strptime(slot[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc).timestamp() // 3600)
            except ValueError:
                continue
            if cp and sp and cp > 0 and sp > 0:
                self.slots[s, k].append((t, 100 * (1 - cp / sp), sp, cp, num(pct)))
                if (s, k, slot) in lowest:
                    self.rival.append(100 * (cp / lowest[s, k, slot] - 1))
        self.snapdisc = defaultdict(dict)       # та же скидка по дням: среднее снимков, вес — как MIN_UNITS
        for u, v in self.slots.items():
            by = defaultdict(list)
            for t, dsc, *_ in v:
                by[t // 24 + 719163].append(dsc)
            for d, x in by.items():
                if d < self.today:
                    self.snapdisc[u][d] = (mean(x), float(MIN_UNITS))

    def events_(self):
        """Ручные записи: рассрочка. Остальные события скрипт находит сам по одной и той же процедуре."""
        self.manual = defaultdict(set)
        members = defaultdict(list)
        for u in self.disc:
            members[u[0], self.group.get(u)].append(u)
        for s, k, g, scope, typ, d in self.rows("events", "shop sku group_key scope type date_msk",
                                                "type IN ('installment_on','installment_off')"):
            for u in ([(s, k)] if k is not None else members[s, str(g)] if scope == "group" else []):
                if day(d):
                    self.manual[typ, u].add(day(d))


# ---------------- обычная скидка по дню жизни партии ----------------

class Curve:
    def __init__(self, D, disc):
        self.D, self.by = D, defaultdict(dict)          # (тип, день) → {партия: скидка}
        acc = defaultdict(list)
        for u, days in disc.items():
            if D.kind.get(u):
                g = (u[0], D.group.get(u))
                st = D.start.get(g)
                for d, (v, w) in days.items():
                    if st and st[0] is not None and 0 <= d - st[0] <= CURVE_DAYS:
                        acc[D.type[u], g, d - st[0]].append((v, w))
        for (typ, g, n), v in acc.items():
            x = sum(a * w for a, w in v) / sum(w for _, w in v)
            self.by[typ, n][g] = x
            self.by[None, n].setdefault(g, x)

    def norm(self, u, d):
        """Медиана других партий того же типа (мало — всех партий) в этот день жизни."""
        g = (u[0], self.D.group.get(u))
        if (self.D.start.get(g) or (None,))[0] is None:
            return None
        n = d - self.D.start[g][0]
        for typ in (self.D.type[u], None):
            v = [x for o, x in self.by.get((typ, n), {}).items() if o != g]
            if len(v) >= 3:
                return median(v)
        return None


def adjusted(D, disc, curve):
    """Скидка, из которой у партий убрана обычная кривая жизни; дни партии без кривой не берутся."""
    out = {}
    for u, days in disc.items():
        if not D.kind.get(u):
            out[u] = days
            continue
        r = {}
        for d, (v, w) in days.items():
            n = curve.norm(u, d)
            if n is not None:
                r[d] = (v - n, w)
        if r:
            out[u] = r
    return out


# ---------------- 1. что общее, а что своё ----------------

def variance(D, disc, batch, min_days):
    """Доли колебаний скидки вокруг своего среднего. Общая часть — средние произведения отклонений РАЗНЫХ товаров
    в один день, поэтому собственный шум товара в неё не попадает."""
    dev, cells = {}, defaultdict(list)
    var = []
    for u, days in disc.items():
        v = {d: x for d, (x, w) in days.items() if w >= MIN_UNITS}
        if bool(D.kind.get(u)) != batch or len(v) < min_days:
            continue
        m = mean(list(v.values()))
        for d, x in v.items():
            dev[u, d] = x - m
            cells[d].append((u, x - m))
            var.append((x - m) ** 2)
    if len(var) < 100:
        return None
    acc = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))    # уровень → неделя → [сумма, пар]

    def pairs(items):
        s = sum(x for _, x in items)
        return (s * s - sum(x * x for _, x in items)) / 2, len(items) * (len(items) - 1) // 2

    for d, items in cells.items():
        prev = pairs(items)
        for level, key in (("all", lambda u: u[0]), ("shop", lambda u: (u[0], D.type.get(u))),
                           ("type", lambda u: (u[0], D.type.get(u), D.group.get(u, u)))):
            part = defaultdict(list)
            for u, x in items:
                part[key(u)].append((u, x))
            cur = [sum(z) for z in zip(*map(pairs, part.values()))]
            a = acc[level][d // 7]
            a[0] += prev[0] - cur[0]
            a[1] += prev[1] - cur[1]
            prev = cur
        a = acc["group"][d // 7]
        a[0] += prev[0]
        a[1] += prev[1]
    total = mean(var)

    def shares(weeks):
        cov = {}
        for level in ("all", "shop", "type", "group"):
            z = [acc[level].get(w, (0, 0)) for w in weeks]
            n = sum(x[1] for x in z)
            cov[level] = sum(x[0] for x in z) / n if n >= 30 else None
        out, last = {}, 0.0
        for level in ("all", "shop", "type", "group"):
            if cov[level] is not None:
                out[level] = 100 * max(0.0, min(cov[level], total) - last) / total
                last = max(last, min(cov[level], total))
            else:
                out[level] = None
        out["rest"] = 100 * (total - last) / total
        return out

    weeks = sorted({d // 7 for d in cells})
    main, rnd = shares(weeks), random.Random(SEED)
    boot = [shares([rnd.choice(weeks) for _ in weeks]) for _ in range(200)]
    noise = [D.noise[k] for k in dev if k in D.noise] if disc is not D.snapdisc else []
    res = {k: (v, quant([b[k] for b in boot if b[k] is not None], .05),
               quant([b[k] for b in boot if b[k] is not None], .95)) for k, v in main.items() if v is not None}
    return dict(shares=res, sd=math.sqrt(total), skus=len({u for u, _ in dev}), points=len(dev), weeks=len(weeks),
                noise=min(100.0, 100 * mean(noise) / total) if noise else None)


def common_days(D, disc):
    """Дни, когда скидка магазина сдвинулась сразу у многих товаров на одной карточке."""
    by = defaultdict(list)
    for u, days in disc.items():
        if not D.kind.get(u):
            for d, (v, w) in days.items():
                p = days.get(d - 1)
                if p and w >= MIN_UNITS and p[1] >= MIN_UNITS:
                    by[u[0], d].append(v - p[0])
    med = {k: (median(v), len(v), sum(x > 0 for x in v) / len(v)) for k, v in by.items() if len(v) >= 5}
    return med, sorted((k for k, v in med.items() if abs(v[0]) >= 3), key=lambda k: -k[1])


# ---------------- 2. процент или цена покупателя ----------------

def passthrough(D, curve):
    """Смена цены продавца от 3 %: на сколько меняется цена покупателя на каждый 1 % (1 — процент держится, 0 —
    держится цена покупателя). Из изменения вычтено то, что в те же дни было у товаров без смены цены."""
    ev = []
    for u, pr in D.price.items():
        days = sorted(pr)
        for a, b in zip(days, days[1:]):
            if b - a > 3 or abs(pr[b] / pr[a] - 1) < .03:
                continue
            before = [x for x in days if b - 3 <= x < b]
            if any(abs(pr[x] / pr[a] - 1) > .015 for x in before):
                continue
            ev.append((u, b, pr[a], pr[b], before))

    def share(u, days):
        v = [(D.disc[u][x][0], D.disc[u][x][1]) for x in days if x in D.disc[u]]
        w = sum(x[1] for x in v)
        return sum(a * q for a, q in v) / w if w >= MIN_UNITS else None

    changed = defaultdict(set)
    for u, b, *_ in ev:
        changed[u].add(b)
    out = defaultdict(list)
    for u, b, p0, p1, before in ev:
        d0 = share(u, before)
        if d0 is None:
            continue
        for lo, hi in ((1, 3), (4, 7)):
            after = [x for x in range(b + lo, b + hi + 1) if x in D.price[u] and abs(D.price[u][x] / p1 - 1) <= .015]
            d1 = share(u, after)
            if d1 is None or any(b < x <= b + hi for x in changed[u]):
                continue
            if D.kind.get(u):
                n0, n1 = [curve.norm(u, x) for x in before], [curve.norm(u, x) for x in after]
                if None in n0 or None in n1:
                    continue
                bg = mean(n1) - mean(n0)
            else:
                ref = []
                for o in D.disc:
                    if o[0] == u[0] and not D.kind.get(o) and o != u and not any(b - 3 <= x <= b + hi for x in changed[o]):
                        x0, x1 = share(o, range(b - 3, b)), share(o, range(b + lo, b + hi + 1))
                        if x0 is not None and x1 is not None:
                            ref.append(x1 - x0)
                if len(ref) < MIN_CONTROLS:
                    continue
                bg = median(ref)
            x = math.log(p1 / p0)
            y = x + math.log(max(.05, 1 - (d1 - bg) / 100) / max(.05, 1 - d0 / 100))
            out[bool(D.kind.get(u)), "up" if x > 0 else "down", (lo, hi)].append((b // 7, x, y, d1 - d0 - bg))
    res = {}
    for key, v in out.items():
        weeks = defaultdict(list)
        for w, x, y, z in v:
            weeks[w].append((x, y))
        if len(v) < 8 or len(weeks) < 4:
            res[key] = (None, None, None, len(v), len(weeks), median([z[3] for z in v]))
            continue

        def beta(ws):
            p = [q for w in ws for q in weeks[w]]
            return sum(x * y for x, y in p) / sum(x * x for x, _ in p)
        rnd, ks = random.Random(SEED), sorted(weeks)
        b = [beta([rnd.choice(ks) for _ in ks]) for _ in range(400)]
        res[key] = (beta(ks), quant(b, .025), quant(b, .975), len(v), len(ks), median([z[3] for z in v]))
    return res


# ---------------- 3. потолок ----------------

def ceiling(D):
    out = {}
    for batch in (False, True):
        v, com, diff = [], [], []
        for u, days in D.raw.items():
            if bool(D.kind.get(u)) != batch:
                continue
            for d, (x, w) in days.items():
                if w >= MIN_UNITS:
                    v.append(x)
                    c = D.commission.get((u, d))
                    if c:
                        com.append(c)
                        diff.append(x - c)
        if v:
            near = sum(-1 <= x <= 1 for x in diff)
            side = (sum(-3 <= x < -1 for x in diff) + sum(1 < x <= 3 for x in diff)) / 2
            out[batch] = dict(n=len(v), q=[quant(v, p) for p in (.05, .25, .5, .75, .95, .99)], top=max(v),
                              com=median(com) if com else None, corr=corr([a + c for a, c in zip(diff, com)], com)
                              if len(com) >= 30 else None, near=near, side=side, above=100 * sum(x > 1 for x in diff) /
                              len(diff) if diff else None)
    return out


# ---------------- 4. когда меняется ----------------

def timing(D):
    hours, scope, holds, share_seen = Counter(), Counter(), [], defaultdict(set)
    seen_hours = Counter()
    changes = defaultdict(list)
    react = defaultdict(list)
    for u, v in D.slots.items():
        last = None
        for a, b in zip(v, v[1:]):
            if b[0] - a[0] > 4:
                last = None
                continue
            seen_hours[b[0] % 24] += 1
            share_seen[u[0], b[0]].add(u)
            if abs(b[2] / a[2] - 1) <= .005 and abs(b[1] - a[1]) >= 1:
                hours[b[0] % 24] += 1
                changes[u[0], b[0]].append(b[1] - a[1])
                if last is not None:
                    holds.append(b[0] - last)
                last = b[0]
        at = {x[0]: x for x in v}
        for a, b in zip(v, v[1:]):               # своя цена изменилась: что со скидкой через N часов
            if b[0] - a[0] <= 4 and abs(b[2] / a[2] - 1) >= .03:
                for h in (0, 3, 6, 12, 24, 48, 72):
                    z = at.get(b[0] + h)
                    if z and abs(z[2] / b[2] - 1) <= .005:
                        react["up" if b[2] > a[2] else "down", h].append((z[1] - a[1], 100 * (z[3] / a[3] - 1)))
    for k, v in changes.items():
        n = len(share_seen[k])
        scope["один товар" if len(v) == 1 else "массово (от 30 % товаров магазина)" if len(v) >= .3 * n and n >= 5
              else "несколько товаров"] += len(v)
    pct = Counter(round(x[4], 1) for v in D.slots.values() for x in v if x[4] is not None)
    whole = sum(n for p, n in pct.items() if abs(p - round(p)) < .05)
    return dict(hours=hours, seen=seen_hours, scope=scope, holds=holds, react=react,
                whole=100 * whole / sum(pct.values()) if pct else None)


# ---------------- 5. события ----------------

# ключ: (название, показатель, правило, порог, вид). lever — меняет продавец; mixed — отчасти следствие самой скидки.
FACTORS = [
    ("Цена продавца ↑ от 3 %", "price", "up", .03, "lever"),
    ("Цена продавца ↓ от 3 %", "price", "down", .03, "lever"),
    ("Зачёркнутая цена к цене ↑ от 10 %", "old_ratio", "up", .10, "lever"),
    ("Минимальная цена ↑ от 3 %", "min_price_eod", "up", .03, "lever"),
    ("Минимальная цена ↓ от 3 %", "min_price_eod", "down", .03, "lever"),
    ("Вошёл в акцию Озона (снимки)", "ozon_actions", "on", 0, "lever"),
    ("Вышел из акций Озона (снимки)", "ozon_actions", "off", 0, "lever"),
    ("Пошли продажи с акцией (заказы)", "action_units_share", "on", 50, "lever"),
    ("Кончились продажи с акцией (заказы)", "action_units_share", "off", 50, "lever"),
    ("Бустинг в акции ↑", "boost_max", "up", .01, "lever"),
    ("Эластичный бустинг включён", "elastic_boost", "on", 0, "lever"),
    ("Автоприменение акций включено", "auto_action_enabled_eod", "on", 0, "lever"),
    ("Своя акция продавца включена", "seller_actions_count_eod", "on", 0, "lever"),
    ("Рассрочка подключена", "installment_on", "manual", 0, "lever"),
    ("Рассрочка отключена", "installment_off", "manual", 0, "lever"),
    ("Реклама товара: включена", "ads_expense", "on", 0, "lever"),
    ("Реклама товара: выключена", "ads_expense", "off", 0, "lever"),
    ("Расход на рекламу ↑ в 1,5 раза", "ads_expense", "surge", 1.5, "lever"),
    ("Расход на рекламу ↓ в 2 раза", "ads_expense", "slump", .5, "lever"),
    ("Остаток ↑ от 50 %", "stock_available", "up", .50, "lever"),
    ("Товар в большем числе кластеров (+2)", "stock_clusters", "step", 2, "lever"),
    ("Товар в меньшем числе кластеров (−2)", "stock_clusters", "drop", 2, "lever"),
    ("Контент-рейтинг ↑", "content_rating", "step", 1, "lever"),
    ("Индекс цены стал выгоднее", "color_index_score_eod", "step", 1, "mixed"),
    ("Индекс цены стал хуже", "color_index_score_eod", "drop", 1, "mixed"),
    ("Локальность продаж ↑ на 10 п. п.", "local_index", "step", 10, "mixed"),
    ("Цены конкурентов WB ↓ от 5 %", "comp_wb_median", "down", .05, "outer"),
    ("Цены конкурентов WB ↑ от 5 %", "comp_wb_median", "up", .05, "outer"),
    ("Заказы ↑ в 1,5 раза", "orders_all_qty", "surge", 1.5, "mixed"),
    ("Заказы ↓ в 2 раза", "orders_all_qty", "slump", .5, "mixed"),
    ("Показы ↑ в 1,5 раза", "hits_view", "surge", 1.5, "mixed"),
    ("Показы ↓ в 2 раза", "hits_view", "slump", .5, "mixed"),
    ("Конверсия в корзину ↑ в 1,3 раза", "conv_tocart", "surge", 1.3, "mixed"),
    ("Новые отзывы (+3 за день)", "product_reviews", "step", 3, "mixed"),
    ("Оценка товара ↑ на 0,1", "product_rating", "step", .1, "mixed"),
    ("Оценка товара ↓ на 0,1", "product_rating", "drop", .1, "mixed"),
]
SHOP_FACTORS = [
    ("Расход магазина на рекламу ↑ в 1,3 раза", "spend", "surge", 1.3),
    ("Расход магазина на рекламу ↓ в 1,3 раза", "spend", "slump", 1 / 1.3),
    ("Оценка товаров магазина ↑", "shop_review_avg", "step", .01),
    ("Доля выгодных цен магазина ↑ на 5 п. п.", "shop_price_green", "step", 5),
    ("Индекс локализации магазина ↑ на 3 п. п.", "shop_localization", "step", 3),
]
FLOW = {"ads_expense", "orders_all_qty", "hits_view", "conv_tocart", "action_units_share"}


def detect(series, rule, thr, flow):
    """Дни события в ряду {день: значение}. Пропуск — это неизвестность, а не ноль: без соседних дней события нет."""
    out, last = [], -10 ** 9
    for d in sorted(series):
        b = series[d]
        if rule in ("surge", "slump") or (flow and rule in ("on", "off")):
            h = [series[x] for x in range(d - 7, d) if x in series]
            if len(h) < 5:
                continue
            m = mean(h)
            if rule == "surge":
                hit = m > 0 and b >= m * thr
            elif rule == "slump":
                hit = m > 0 and b <= m * thr
            elif thr:                                       # доля: было меньше 20, стало от thr — и наоборот
                hit = m < 20 and b >= thr if rule == "on" else m >= thr + 20 and b < 20
            else:
                hit = max(h) <= 0 < b if rule == "on" else min(h) > 0 >= b
        else:
            a = series.get(d - 1)
            if a is None:
                continue
            hit = {"up": a > 0 and b >= a * (1 + thr) and b > a, "down": a > 0 and b <= a * (1 - thr),
                   "on": a <= 0 < b, "off": a > 0 >= b, "step": b >= a + thr - 1e-9, "drop": b <= a - thr + 1e-9}[rule]
        if hit:
            if d - last > QUIET:
                out.append(d)
            last = d
    return out


class Panel:
    """Изменения скидки по окнам вокруг любой даты."""

    def __init__(self, D, disc):
        self.D, self.disc, self.memo = D, disc, {}
        self.peers = defaultdict(list)
        for u in disc:
            self.peers[u[0], bool(D.kind.get(u))].append(u)

    def level(self, u, d, w):
        days, s, q = self.disc[u], 0.0, 0.0
        for x in range(d + w[0], d + w[1] + 1):
            z = days.get(x)
            if z:
                s += z[0] * z[1]
                q += z[1]
        return s / q if q >= MIN_UNITS else None

    def diff(self, u, d, w):
        key = (u, d, w)
        if key not in self.memo:
            # EARLY: сколько скидка прошла ДО события, в том числе за последний день перед ним
            a, b = (self.level(u, d, EARLY), self.level(u, d, LATE)) if w == EARLY else \
                   (self.level(u, d, PRE), self.level(u, d, w))
            self.memo[key] = b - a if a is not None and b is not None else None
        return self.memo[key]


def effects(P, dates, batch):
    """dates: {товар: [дни события]} → окно → {неделя: [эффекты]}, событий."""
    out, used = {w: defaultdict(list) for w in WINDOWS + (EARLY,)}, set()
    for u, ds in dates.items():
        if u not in P.disc or bool(P.D.kind.get(u)) != batch:
            continue
        for d in ds:
            for w in WINDOWS + (EARLY,):
                own = P.diff(u, d, w)
                if own is None:
                    continue
                g = P.D.group.get(u)
                ref = []
                for o in P.peers[u[0], batch]:
                    if o == u or (g is not None and P.D.group.get(o) == g):
                        continue
                    z = P.diff(o, d, w)
                    if z is None:
                        continue
                    od = dates.get(o, ())
                    i = bisect_left(od, d - QUIET)
                    if i < len(od) and od[i] <= d + max(w[1], 0):
                        continue
                    ref.append(z)
                if len(ref) < MIN_CONTROLS:
                    if not batch:
                        continue
                    ref = [0.0]                 # у партии сравнение — кривая других партий, она уже вычтена
                out[w][d // 7].append(own - median(ref))
                used.add((u, d))
    return out, len(used)


def summary(out, n, rnd):
    """Неделя — одно наблюдение: события одной недели зависят друг от друга."""
    r = {"events": n}
    for w, weeks in out.items():
        v = [mean(weeks[k]) for k in sorted(weeks)]
        r[w] = dict(eff=mean(v), half=half_width(v), weeks=len(v),
                    p=sign_test(v, rnd) if len(v) >= MIN_WEEKS else None) if v else None
    return r


def factor_dates(D, factor):
    name, col, rule, thr, _ = factor
    if rule == "manual":
        return {u: sorted(v) for (t, u), v in D.manual.items() if t == col}
    out = {}
    for u in sorted(D.disc.keys() | D.snapdisc.keys()):
        s = {d: r[col] for d, r in D.m.get(u, {}).items() if col in r}
        ds = detect(s, rule, thr, col in FLOW)
        if ds:
            out[u] = ds
    return out


def shifted(P, dates, rnd):
    """Плацебо: все события товара сдвигаются по кругу на одно случайное число его дней. Число событий и промежутки
    те же; отбирать даты «подальше от настоящих» нельзя — такой отбор сам создаёт ложные сдвиги."""
    out = {}
    for u, ds in dates.items():
        own = sorted(P.disc.get(u, ()))
        if len(own) >= 5:
            k = rnd.randrange(len(own) // 5, len(own) - len(own) // 5)
            out[u] = sorted({own[(bisect_left(own, d) + k) % len(own)] for d in ds})
    return out


def study(D, disc, dates):
    P, rnd, res = Panel(D, disc), random.Random(SEED), []
    for real in (True, False):
        for batch in (False, True):
            rows = []
            for f in FACTORS:
                ds = dates[f[0]] if real else shifted(P, dates[f[0]], rnd)
                rows.append((f, summary(*effects(P, ds, batch), rnd)))
            cells = [(r, w) for _, r in rows for w in WINDOWS if r[w]]
            for (r, w), q in zip(cells, bh([r[w]["p"] for r, w in cells])):
                r[w]["q"] = q
            res.append((real, batch, rows))
        log("  события: %s — готово" % ("настоящие даты" if real else "случайные даты"))
    return res


def verdict(r):
    """→ (код, слова). Коды: yes, before, no, few."""
    best = None
    for w in WINDOWS:
        x = r[w]
        if x and x.get("q") is not None and x["q"] < .05 and abs(x["eff"]) >= 1 and \
                (best is None or abs(x["eff"]) > abs(r[best]["eff"])):
            best = w
    if best:
        e = r[EARLY]
        if e is None:
            return "few", "есть сдвиг, но что было до события — неизвестно"
        if (e["p"] is not None and e["p"] < .1 and abs(e["eff"]) >= 1) or abs(e["eff"]) >= abs(r[best]["eff"]) / 2:
            return "before", "скидка менялась ещё до события"
        return "yes", "**связь есть: %s п. п., %s**" % (fmt(r[best]["eff"], 1, True), span(best))
    tight = [r[w] for w in WINDOWS[1:3] if r[w] and r[w]["weeks"] >= MIN_WEEKS and r[w]["half"] is not None]
    if len(tight) == 2 and all(abs(x["eff"]) + x["half"] < 2 for x in tight):
        return "no", "влияния от 2 п. п. нет (дни 1–7)"
    return "few", "данных мало"


def span(w):
    return "в тот же день" if w == (0, 0) else "дни %d–%d" % w


def shop_study(D, disc):
    """События уровня магазина: сравнить можно только с другими магазинами."""
    shops = sorted({u[0] for u in disc})
    if len(shops) < 2:
        return []
    P, out, rnd = Panel(D, disc), [], random.Random(SEED)

    def shop_diff(s, d, w):
        v = [z for z in (P.diff(u, d, w) for u in P.peers[s, False]) if z is not None]
        return median(v) if len(v) >= 5 else None

    for name, col, rule, thr in SHOP_FACTORS:
        acc, n = {w: defaultdict(list) for w in WINDOWS + (EARLY,)}, 0
        ser = {}
        for s in shops:
            by = defaultdict(list)
            for u, days in D.m.items():
                if u[0] == s:
                    for d, r in days.items():
                        x = r.get("ads_expense" if col == "spend" else col)
                        if x is not None:
                            by[d].append(x)
            ser[s] = detect({d: sum(v) if col == "spend" else median(v) for d, v in by.items()}, rule, thr,
                            col == "spend")
        for s in shops:
            for d in ser[s]:
                hit = False
                for w in acc:
                    a = shop_diff(s, d, w)
                    b = [z for z in (shop_diff(o, d, w) for o in shops if o != s and
                                     not any(d - QUIET <= x <= d + max(w[1], 0) for x in ser[o])) if z is not None]
                    if a is not None and b:
                        acc[w][d // 7].append(a - median(b))
                        hit = True
                n += hit
        out.append(((name, col, rule, thr, "shop"), summary(acc, n, rnd)))
    cells = [(r, w) for _, r in out for w in WINDOWS if r[w]]
    for (r, w), q in zip(cells, bh([r[w]["p"] for r, w in cells])):
        r[w]["q"] = q
    return out


# ---------------- партии ----------------

def batches(D):
    """Строка на партию: что было на старте и какой стала скидка."""
    members, back = defaultdict(list), defaultdict(list)
    for u in D.disc:
        if D.kind.get(u):
            members[u[0], D.group[u]].append(u)
        else:
            for d, (v, w) in D.disc[u].items():
                if w >= MIN_UNITS:
                    back[u[0], d].append(v)
    out = []
    for g, us in members.items():
        st, first, fp = D.start[g]
        by, units = {}, {}
        for n in range(0, CURVE_DAYS + 1):
            z = [D.disc[u][st + n] for u in us if st + n in D.disc[u]]
            q = sum(x[1] for x in z)
            units[n] = sum(D.units.get((u, st + n), 0) for u in us)
            if q >= MIN_UNITS:
                by[n] = sum(a * w for a, w in z) / q

        def avg(a, b):
            v = [by[n] for n in range(a, b + 1) if n in by]
            return mean(v) if v else None

        def early(col, how, a=0, b=1):
            v = [D.m[u][st + n][col] for u in us for n in range(a, b + 1) if col in D.m.get(u, {}).get(st + n, {})]
            return how(v) if v else None
        if avg(0, 1) is None or avg(2, 7) is None:
            continue
        price = early("price", median)
        bg = [x for n in range(2, 8) for x in back.get((g[0], st + n), ())]
        ads, sales = early("ads_expense", sum), sum(D.units.get((u, st + n), 0) * (D.price.get(u, {}).get(st + n) or 0)
                                                    for u in us for n in (0, 1))
        week = {n: v for n, v in by.items() if n <= 10}
        full = sum(n in by for n in range(11)) >= 8
        out.append(dict(
            type=D.type[us[0]], start=st, d01=avg(0, 1), d24=avg(2, 4), d27=avg(2, 7), d814=avg(8, 14), d1530=avg(15, 30),
            peak=max(week, key=week.get) if full else None,
            f={"Цена на старте, ₽": price,
               "Цена на старте к цене первой продажи": price / fp if price and fp else None,
               "Дней продаж до старта (по завышенной цене)": st - first if first else None,
               "Заказов в дни 0–1, шт": units[0] + units[1],
               "Доля продаж с акцией в дни 0–1, %": early("action_units_share", mean),
               "Бустинг в акции в дни 0–1": early("boost_max", max),
               "Реклама в дни 0–1, % от продаж": 100 * ads / sales if ads is not None and sales else None,
               "Остаток на старте, шт": early("stock_available", sum, 0, 0),
               "Кластеров с товаром на старте": early("stock_clusters", max),
               "Сколько SKU в партии": len(us),
               "Индекс цены на старте (1–4)": early("color_index_score_eod", mean),
               "Скидка остальных товаров магазина в эти дни, %": median(bg) if len(bg) >= 5 else None}))
    return sorted(out, key=lambda x: x["start"])


def batch_factors(bs, rnd):
    """Ранговая связь условий старта со скидкой дней 2–7; значения сравниваются внутри типа товара."""
    out = []
    if not bs:
        return out
    for name in bs[0]["f"]:
        by = defaultdict(list)
        for b in bs:
            if b["f"][name] is not None:
                by[b["type"]].append((b["f"][name], b["d27"]))
        groups = []
        for v in by.values():
            if len(v) >= 3:
                a, y = ranks([x for x, _ in v]), ranks([z for _, z in v])
                k = len(v) - 1
                groups.append(([x / k - .5 for x in a], [x / k - .5 for x in y]))
        n = sum(len(a) for a, _ in groups)
        r = corr([x for a, _ in groups for x in a], [x for _, y in groups for x in y]) if n >= 8 else None
        if r is None:
            out.append([name, n, None, None, None])
            continue
        hit = 0
        for _ in range(2000):                       # перестановки внутри типа
            ys = []
            for _, y in groups:
                y = y[:]
                rnd.shuffle(y)
                ys += y
            z = corr([x for a, _ in groups for x in a], ys)
            hit += abs(z or 0) >= abs(r) - 1e-9
        out.append([name, n, r, (hit + 1) / 2001, None])
    for row, q in zip(out, bh([x[3] for x in out])):
        row[4] = q
    return out


def experiment_size(P, batch):
    """Разброс изменения скидки за неделю у похожих товаров без вмешательства → сколько наблюдений нужно на группу."""
    v = []
    for (s, b), us in P.peers.items():
        if b == batch:
            days = sorted({d for u in us for d in P.disc[u]})
            for d in days[::7]:
                z = [x for x in (P.diff(u, d, (1, 3)) for u in us) if x is not None]
                if len(z) >= 4:
                    m = mean(z)
                    v += [(x - m) * math.sqrt(len(z) / (len(z) - 1)) for x in z]
    if len(v) < 30:
        return None
    s = math.sqrt(mean([x * x for x in v]))
    return s, {e: max(6, math.ceil(2 * (2.8 * s / e) ** 2)) for e in (2, 3, 5)}


# ---------------- отчёт ----------------

def report(D):
    names = {s: "магазин %d" % (i + 1) for i, s in enumerate(sorted({u[0] for u in D.disc}))}
    kinds = {False: "товары на одной карточке", True: "партии"}
    o, top = [], []
    log("кривая партий…")
    curve = Curve(D, D.disc)
    adj = adjusted(D, D.disc, curve)

    # --- данные
    days = sorted({d for v in D.disc.values() for d in v})
    snapdays = sorted({d for v in D.snapdisc.values() for d in v})
    o += ["## Какие данные есть", ""]
    rows = []
    for s in names:
        for b in (False, True):
            us = [u for u in D.disc if u[0] == s and bool(D.kind.get(u)) == b]
            pts = [(d, w) for u in us for d, (_, w) in D.disc[u].items()]
            if pts:
                rows.append([names[s], kinds[b], len(us), len(pts), sum(w >= MIN_UNITS for _, w in pts),
                             iso(min(d for d, _ in pts)), iso(max(d for d, _ in pts))])
    o += table(["Магазин", "Вид", "Товаров", "Товаро-дней", "из них от %d шт" % MIN_UNITS, "с", "по"], rows)
    o += ["Снимки цены покупателя каждые 3 часа: " + ("%s — %s, дней %d, товаров %d." % (
        iso(snapdays[0]), iso(snapdays[-1]), len(snapdays), len(D.snapdisc)) if snapdays else "нет."), ""]
    first = {}
    for r in D.m.values():
        for d, x in r.items():
            for c in x:
                if d < first.get(c, 10 ** 9):
                    first[c] = d
    o += ["С какого дня есть показатели: " + ", ".join("%s — %s" % (c, iso(d)) for c, d in
                                                        sorted(first.items(), key=lambda z: z[1])) + ".", ""]
    types = Counter((D.type[u], bool(D.kind[u])) for u in D.disc)
    o += ["Что посчитано партиями: " + (", ".join("%s (%d)" % (t, n) for (t, b), n in types.most_common() if b) or "ничего") +
          ". Остальное: " + ", ".join("%s (%d)" % (t, n) for (t, b), n in types.most_common(15) if not b) + ".", ""]
    both = [(D.raw[u][d][0], D.snapdisc[u][d][0]) for u in D.raw for d in D.raw[u]
            if D.raw[u][d][1] >= MIN_UNITS and d in D.snapdisc.get(u, {})]
    if len(both) >= 20:
        o += ["Скидка по заказам и по снимкам за тот же день: медиана разницы %s п. п., связь %s (дней %d)." % (
            fmt(median([a - b for a, b in both]), 1, True), fmt(corr(*zip(*both)), 2), len(both)), ""]
    o += ["Тот же товар в тот же день: с картой Ozon Банка скидка на %s п. п. больше (сравнений %d), с Premium — на %s "
          "(сравнений %d). Эта разница из расчётов убрана." % (fmt(D.gap["bank"][0], 1, True), D.gap["bank"][1],
                                                               fmt(D.gap["premium"][0], 1, True), D.gap["premium"][1]), ""]
    if D.notes:
        o += ["Замечания: " + "; ".join(dict.fromkeys(D.notes)) + ".", ""]

    # --- 1
    log("1. общее и своё…")
    o += ["## 1. Сколько в колебаниях скидки общего, а сколько своего", "",
          "Доля колебаний вокруг обычной скидки товара; в скобках — интервал 90 %. «Общее для всех» — оба магазина "
          "двигаются вместе. У партий обычная кривая жизни уже вычтена.", ""]
    level = [("all", "Общее для всех магазинов"), ("shop", "Общее для магазина"), ("type", "Общее для типа товара"),
             ("group", "Общее для партии / группы"), ("rest", "Только этот товар и случайность")]
    for title, src, b, least in (("заказы, " + kinds[False], adj, False, 10), ("заказы, " + kinds[True], adj, True, 5),
                                 ("снимки, " + kinds[False], D.snapdisc, False, 7)):
        v = variance(D, src, b, least)
        o += ["**%s**" % title.capitalize(), ""]
        if not v:
            o += ["Данных мало.", ""]
            continue
        o += table(["Часть", "Доля"], [[t, "%s %% (%s–%s)" % tuple(fmt(x, 0) for x in v["shares"][k]) if k in v["shares"]
                                        else "не отделить: мало пар товаров"] for k, t in level])
        o += ["Обычное отклонение %s п. п.; товаров %d, товаро-дней %d, недель %d.%s" % (
            fmt(v["sd"]), v["skus"], v["points"], v["weeks"],
            " Из-за малого числа заказов в день (разные покупатели — разная скидка) случайность — около %s %%." %
            fmt(v["noise"], 0) if v["noise"] is not None else ""), ""]
        if src is adj:
            joint = "shop" not in v["shares"]          # в магазине один тип товара — его не отделить от магазина
            outer = sum(v["shares"][k][0] for k in (("all", "type") if joint else ("all", "shop")) if k in v["shares"])
            top.append("**%s:** около %s %% колебаний скидки — общие для %s: изменением одной карточки их не "
                       "сдвинуть." % (kinds[b].capitalize(), fmt(outer, 0), "магазина и типа товара" if joint else "магазина"))
    med, jumps = common_days(D, D.disc)
    o += ["**Дни, когда скидка сдвинулась сразу у многих товаров (от 3 п. п.)** — всего %d" % len(jumps), ""]
    if jumps:
        o += table(["День", "Магазин", "Сдвиг, п. п.", "Товаров", "Выросла у", "Другие магазины в тот же день"],
                   [[iso(d), names[s], fmt(med[s, d][0], 1, True), med[s, d][1], fmt(100 * med[s, d][2], 0) + " %",
                     ", ".join(fmt(med[x, d][0], 1, True) for x in names if x != s and (x, d) in med) or "—"]
                    for s, d in jumps[:30]])
    week = defaultdict(list)
    for (s, d), v in med.items():
        week[date.fromordinal(d).weekday()].append(v[0])
    if week:
        o += ["Среднее изменение за сутки по дням недели, п. п.: " + ", ".join(
            "%s %s" % (n, fmt(mean(week[i]), 1, True)) for i, n in enumerate("пн вт ср чт пт сб вс".split()) if week[i]) + ".", ""]

    # --- 2
    log("2. процент или цена покупателя…")
    o += ["## 2. Озон держит процент или цену покупателя", "",
          "Цена продавца изменилась на 1 % — на сколько процентов изменилась цена покупателя. **1** — процент скидки "
          "прежний; **0** — Озон сохранил цену покупателя, а процент «вырос» или «упал» только на бумаге.", ""]
    ps = passthrough(D, curve)
    o += table(["Вид", "Цена", "После", "Перенос в цену покупателя (95 %)", "Скидка, п. п.", "Смен цены", "Недель"],
               [[kinds[b], {"up": "подняли", "down": "снизили"}[w], span(lag),
                 "%s (%s–%s)" % (fmt(r[0], 2), fmt(r[1], 2), fmt(r[2], 2)) if r[0] is not None else "данных мало",
                 fmt(r[5], 1, True), r[3], r[4]] for (b, w, lag), r in sorted(ps.items())])
    for b in (False, True):
        r = ps.get((b, "up", (1, 3)))
        if r and r[0] is not None:
            top.append("**%s, цену подняли:** на 1 %% вашей цены цена покупателя выросла на %s %% (интервал %s–%s)." % (
                kinds[b].capitalize(), fmt(r[0], 2), fmt(r[1], 2), fmt(r[2], 2)))

    # --- 3
    o += ["## 3. Есть ли потолок", ""]
    rows = []
    for b, r in ceiling(D).items():
        rows.append([kinds[b], r["n"]] + [fmt(x) for x in r["q"]] + [
            fmt(r["top"]), fmt(r["com"]), fmt(r["corr"], 2), "%d / %s" % (r["near"], fmt(r["side"], 0)), fmt(r["above"], 0)])
    o += table(["Вид", "Дней", "5 %", "25 %", "медиана", "75 %", "95 %", "99 %", "макс.", "Комиссия, %",
                "Связь с комиссией", "Дней у комиссии ±1 / рядом", "Скидка выше комиссии, %"], rows)
    o += ["Если скидка упирается в комиссию, дней «у комиссии ±1» заметно больше, чем рядом, а «выше комиссии» почти нет.", ""]
    if len(D.rival) >= 100:
        near = [sum(a <= x < a + 2 for x in D.rival) for a in range(-15, 15, 2)]
        o += ["Цена покупателя к минимальной цене конкурентов на Ozon (снимков %d): медиана %s %%. Распределение от −15 до "
              "+15 %% шагом 2: %s. Пик около нуля — Озон подгоняет цену под конкурента." % (
                  len(D.rival), fmt(median(D.rival), 1, True), ", ".join(map(str, near))), ""]

    # --- 4
    log("4. время изменений…")
    o += ["## 4. Когда скидка меняется", ""]
    t = timing(D)
    if not sum(t["hours"].values()):
        o += ["Снимков цены покупателя мало — не посчитать.", ""]
    else:
        n = sum(t["hours"].values())
        o += ["Изменений от 1 п. п. при неизменной цене продавца: %d. Между двумя изменениями у товара в среднем (медиана) %s ч." %
              (n, fmt(median(t["holds"]), 0) if t["holds"] else "—"), ""]
        o += table(["Снимок (Москва), ч", "Изменений", "На 100 снимков"],
                   [["%02d:00" % h, t["hours"][h], fmt(100 * t["hours"][h] / t["seen"][h])] for h in sorted(t["seen"])])
        o += ["Сколько товаров меняется вместе: " + ", ".join("%s — %s %%" % (k, fmt(100 * v / n, 0))
                                                               for k, v in t["scope"].most_common()) + ".",
              "Целых процентов среди скидок, которые показывает Озон: %s %%." % fmt(t["whole"], 0), ""]
        rows = []
        for w in ("up", "down"):
            for h in (0, 3, 6, 12, 24, 48, 72):
                v = t["react"].get((w, h))
                if v:
                    rows.append([{"up": "подняли", "down": "снизили"}[w], h, len(v), fmt(median([x[0] for x in v]), 1, True),
                                 fmt(median([x[1] for x in v]), 1, True)])
        if rows:
            o += ["**После смены вашей цены от 3 %** (0 — первый снимок с новой ценой; без поправки на общий фон)", ""]
            o += table(["Цену", "Часов", "Случаев", "Скидка, п. п.", "Цена покупателя, %"], rows)

    # --- 5
    log("5. события…")
    dates = {f[0]: factor_dates(D, f) for f in FACTORS}
    o += ["## 5. Что происходит со скидкой после событий", "",
          "Числа — изменение скидки товара в п. п. к трём дням до события **сверх** похожих товаров магазина без события "
          "(± — интервал 95 %). «До» — сколько скидка уже прошла перед событием (два последних дня к четырём раньше): если много, скидка изменилась "
          "раньше, и событие — не причина. Один день может попасть в несколько строк: например, цену сменили вместе с акцией.", ""]
    lever = {"lever": "", "mixed": " ¹", "outer": " ²", "shop": ""}

    def show(rows):
        def cell(x):
            return "—" if not x else fmt(x["eff"], 1, True) + (" ±" + fmt(x["half"]) if x["half"] is not None else "")
        return table(["Событие", "Событий", "Недель", "До", "Тот же день", "Дни 1–3", "Дни 4–7", "Дни 8–14", "Вывод"],
                     [[f[0] + lever[f[4]], r["events"], max(r[w]["weeks"] if r[w] else 0 for w in WINDOWS), cell(r[EARLY])] +
                      [cell(r[w]) for w in WINDOWS] + [verdict(r)[1]]
                      for f, r in sorted(rows, key=lambda z: ("yes before no few".split().index(verdict(z[1])[0]),
                                                              -z[1]["events"])) if r["events"]])

    found = defaultdict(list)
    runs = [("по заказам", study(D, adj, dates))]
    if len(snapdays) >= 21:
        log("  то же по снимкам")
        sc = Curve(D, D.snapdisc)
        runs.append(("по снимкам цены покупателя", study(D, adjusted(D, D.snapdisc, sc), dates)))
    else:
        o += ["По снимкам цены покупателя этот раздел считается от 21 дня истории, сейчас %d." % len(snapdays), ""]
    for title, res in runs:
        real = {b: rows for ok, b, rows in res if ok}
        fake = {b: rows for ok, b, rows in res if not ok}
        for b in (False, True):
            o += ["**%s, %s**" % (kinds[b].capitalize(), title), ""]
            if not any(r["events"] for _, r in real[b]):
                o += ["Событий с достаточными данными нет.", ""]
                continue
            o += show(real[b])
            cnt = [sum(verdict(r)[0] in ("yes", "before") for _, r in x[b]) for x in (real, fake)]
            o += ["Проверка на случайных датах: находок %d, на настоящих — %d.%s" % (
                cnt[1], cnt[0], " Находкам этой таблицы верить нельзя." if cnt[1] and cnt[1] >= cnt[0] else ""), ""]
            if cnt[0] > cnt[1]:
                for f, r in real[b]:
                    code, words = verdict(r)
                    if code in ("yes", "no"):
                        found[title, b, code, f[4]].append((f[0], words))
    o += ["¹ Может быть следствием скидки, а не причиной: скидка выросла — выросли и заказы. ² От продавца не зависит.", ""]
    for title, _ in runs:
        for b in (False, True):
            for code, text in (("yes", "после чего скидка менялась"), ("no", "что заметно не влияет")):
                v = [n + (" (" + w.strip("*").replace("связь есть: ", "") + ")" if code == "yes" else "")
                     for n, w in found[title, b, code, "lever"]]
                if v:
                    top.append("**%s, %s — %s:** %s." % (kinds[b].capitalize(), title, text, "; ".join(v)))
    sh = shop_study(D, adj)
    if any(r["events"] for _, r in sh):
        o += ["**Весь магазин к другим магазинам** (события уровня магазина, товары на одной карточке)", ""] + show(sh)

    # --- партии
    log("партии…")
    bs = batches(D)
    o += ["## 6. Партии: день жизни и условия старта", ""]
    rows = []
    for n in list(range(0, 15)) + [17, 20, 25, 30, 40]:
        v = list(curve.by.get((None, n), {}).values())
        if len(v) >= 3:
            rows.append([n, len(v), fmt(median(v)), fmt(quant(v, .25)) + "–" + fmt(quant(v, .75))])
    o += table(["День партии", "Партий", "Скидка, % (медиана)", "Середина партий 25–75 %"], rows) if rows else ["Партий мало.", ""]
    grew = [b for b in bs if b["d24"] is not None]
    fell = [b for b in bs if b["d24"] is not None and b["d814"] is not None]
    if len(grew) >= 5:
        up = sum(b["d24"] >= b["d01"] + 1 for b in grew)
        dn = sum(b["d814"] <= b["d24"] - 1 for b in fell)
        peaks = Counter(b["peak"] for b in bs if b["peak"] is not None)
        o += ["На 2–4 день скидка выше, чем в дни 0–1 (от 1 п. п.): %d из %d партий, медиана изменения %s п. п." % (
            up, len(grew), fmt(median([b["d24"] - b["d01"] for b in grew]), 1, True)),
              "К дням 8–14 снизилась: %d из %d, медиана %s п. п." % (dn, len(fell), fmt(median(
                  [b["d814"] - b["d24"] for b in fell]) if fell else None, 1, True)),
              "День наибольшей скидки (первые 10 дней): " + ", ".join("%d-й — %d" % x for x in sorted(peaks.items())) + ".", ""]
        top.append("**Рост на 2–4 день** — у %d из %d партий; **спад к дням 8–14** — у %d из %d." % (up, len(grew), dn, len(fell)))
    fs = batch_factors(bs, random.Random(SEED))
    if fs:
        o += ["**Что на старте связано со скидкой дней 2–7** (сравнение внутри типа товара; связь от −1 до +1)", ""]
        o += table(["Условие старта", "Партий", "Связь", "Вывод"], [[n, k, fmt(r, 2, True), "партий мало" if r is None else
                    "**связь есть**" if q < .1 else "намёк, проверить" if p < .1 else "не видно"] for n, k, r, p, q in fs])
        o += ["Это связь, а не доказанная причина: условия старта меняются вместе.", ""]
        good = [n + (" ↑" if r > 0 else " ↓") for n, k, r, p, q in fs if q is not None and q < .1]
        if good:
            top.append("**Старт партии:** скидка дней 2–7 выше, когда: " + "; ".join(good) + ".")
        o += ["**Партии**", ""]
        o += table(["№", "Тип", "Старт", "Дни 0–1", "Дни 2–4", "Дни 8–14", "Дни 15–30", "Цена к первой", "Дней до старта",
                    "Заказов 0–1", "Акция, %", "Реклама, %"],
                   [[i + 1, b["type"], iso(b["start"]), fmt(b["d01"]), fmt(b["d24"]), fmt(b["d814"]), fmt(b["d1530"]),
                     fmt(b["f"]["Цена на старте к цене первой продажи"], 2),
                     fmt(b["f"]["Дней продаж до старта (по завышенной цене)"], 0), fmt(b["f"]["Заказов в дни 0–1, шт"], 0),
                     fmt(b["f"]["Доля продаж с акцией в дни 0–1, %"], 0), fmt(b["f"]["Реклама в дни 0–1, % от продаж"])]
                    for i, b in enumerate(bs)][-80:])

    # --- эксперименты
    o += ["## 7. Сколько наблюдений нужно эксперименту", "",
          "Наблюдение — один товар, у которого что-то поменяли и сравнили дни 1–3 с тремя днями до. На каждую из двух групп "
          "(меняли / не трогали), чтобы заметить эффект в 8 случаях из 10. Начинать в разные недели: "
          "изменения одной недели зависят друг от друга.", ""]
    P, rows = Panel(D, adj), []
    for b in (False, True):
        r = experiment_size(P, b)
        rows.append([kinds[b]] + ([fmt(r[0])] + [r[1][e] for e in (2, 3, 5)] if r else ["данных мало", "—", "—", "—"]))
    o += table(["Вид", "Обычный разброс, п. п.", "Эффект 2 п. п.", "3 п. п.", "5 п. п."], rows)

    head = ["# От чего зависит скидка Озона", "",
            "Данные: %s — %s. Посчитано %s." % (iso(days[0]), iso(days[-1]), datetime.now(MSK).strftime("%d.%m.%Y %H:%M")), "",
            "## Коротко", ""] + ["- " + x for x in top] + [
                "- Это история, а не опыт: «связь есть» — повод проверить экспериментом, а не доказанная причина.", ""]
    return "\n".join(head + o)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="study", description="От чего зависит скидка Озона: отчёт по собранной базе")
    root = os.environ.get("OZON_DATA_DIR") or "data"
    ap.add_argument("--db", default=os.path.join(root, "ozon.db"))
    ap.add_argument("--batch-types", default=BATCH, help="какие типы товара продаются партиями (регулярное выражение)")
    ap.add_argument("--out", help="папка для архива с отчётом (по умолчанию exports рядом с базой)")
    ap.add_argument("--no-save", action="store_true", help="только на экран")
    a = ap.parse_args(argv)
    if not os.path.isfile(a.db):
        log("Нет базы: %s. Укажите --db путь/к/ozon.db" % a.db)
        return 2
    t0 = time.time()
    log("База: %s, %d МБ" % (a.db, os.path.getsize(a.db) >> 20))
    code = 0
    try:
        D = Data(a.db, datetime.now(MSK).date().toordinal(), a.batch_types)
        if D.disc:
            text = report(D)
        else:
            code, text = 1, "В базе нет заказов FBO с известной оплатой покупателя — считать нечего.\n" + "; ".join(D.notes)
    except Exception:                # архив появляется и при сбое: по тексту ошибки видно, что исправить
        code, text = 1, "Скрипт остановился с ошибкой. Пришлите этот текст разработчику.\n\n" + traceback.format_exc()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(text)
    if not a.no_save:
        folder = a.out or os.path.join(os.path.dirname(os.path.abspath(a.db)), "exports")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "discount_study_%s.zip" % datetime.now(MSK).strftime("%Y-%m-%d_%H%M"))
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("discount_study.md", text)
        log("Отчёт: %s — в программе «Данные» → «Выгрузки»" % path)
    log("Готово за %d с" % (time.time() - t0) if not code else "НЕ ПОСЧИТАНО: причина — в тексте выше и в архиве")
    return code


if __name__ == "__main__":
    sys.exit(main())
