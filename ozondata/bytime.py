"""Выгрузка «По часам и минутам» (вкладка «Данные»): от и до с точностью до минуты, шаг от 1 минуты до суток.

Только показатели, у которых есть точное время: заказы, возвраты, отзывы и вопросы — по времени события; остаток и
цены — последний ответ Озона к концу промежутка; расход рекламы — разница снимков «с начала дня» (их раз в час, поэтому
шаг мельче часа для него не даём). Показы, корзину и позиции Озон отдаёт только по дням — их здесь нет.

Всё время — московское. Промежутки ровные по часам суток; первый и последний обрезаются по «от» и «до». Заказы — не
дальше последнего удачного сбора: дальше были бы ложные нули.
"""
import csv
import json
import os
from collections import deque
from datetime import datetime, timedelta

from . import adalert, config, db, shops, xlsx
from .export import _csv_value
from .stockflow import _dt

MSK_SEC = 3 * 3600
STEPS = (1, 5, 10, 15, 30, 60, 120, 180, 360, 720, 1440)     # минут; все делят сутки — границы не плывут
LIST = "orders"             # вместо шага: каждый заказ отдельной строкой
BY = ("shop", "group", "sku")
FORMATS = ("xlsx", "csv")
MAX_ROWS = 500000
STALE = 24 * 3600           # остаток и цену старше суток за нынешние не выдаём
COLOR = {"SUPER": "супервыгодная", "GREEN": "выгодная", "YELLOW": "умеренная", "RED": "невыгодная",
         "WITHOUT_INDEX": "без индекса"}
BLOCKS = {
    "orders": ["Заказов", "Заказано, шт", "Сумма заказов, ₽", "Из них отменено на сейчас, шт"],
    "paid": ["Средняя цена продавца, ₽", "Платит покупатель, ₽", "Скидка Озона, %"],
    "returns": ["Вернул покупатель, шт", "Отмены и возвраты прибыли на склад, шт"],
    "reviews": ["Отзывов", "Средняя оценка", "Вопросов"],
    "stock": ["Остаток, шт", "Остаток на (МСК)"],
    "prices": ["Цена продавца по снимку, ₽", "Цена для покупателя по снимку, ₽", "Индекс цены"],
    "ads": ["Расход рекламы, ₽"],
}
EVENTS = ("orders", "paid", "returns", "reviews")
LIST_HEAD = ["Дата", "Время (МСК)", "Магазин", "Отправление", "Заказ", "Группа", "Артикул", "SKU", "Товар", "Кол-во",
             "Цена продавца, ₽", "Платит покупатель, ₽", "Скидка Озона, %", "Сумма, ₽", "Статус", "Причина отмены", "Схема",
             "Кластер отправки", "Кластер доставки", "Город", "Способ оплаты", "Premium", "Юрлицо", "Акции"]


def _ts(iso):
    """Время из базы → секунды; не время (пусто, только дата) — None."""
    if not iso or len(str(iso)) < 16:
        return None
    try:
        return _dt(iso).timestamp()
    except ValueError:
        return None


def _msk(ts, fmt="%Y-%m-%d %H:%M"):
    return datetime.fromtimestamp(ts, config.MSK).strftime(fmt)


def _bound(s, name):
    try:
        d = datetime.fromisoformat(str(s or "").strip().replace(" ", "T"))
    except ValueError:
        raise ValueError("Укажите дату и время «%s»" % name)
    if name == "до" and (d.hour, d.minute) == (23, 59):      # «до 23:59» — сутки целиком
        d = d.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return int(d.replace(tzinfo=config.MSK).timestamp())


def _orders_until(shop):
    """До какого времени заказы точно собраны: начало последнего удачного сбора."""
    t = db.rows("SELECT MAX(started_at) t FROM run_methods WHERE shop=? AND collector='postings' AND status='ok'", (shop,))[0]["t"] \
        or db.rows("SELECT MAX(collected_at) t FROM hist_posting WHERE shop=?", (shop,))[0]["t"]
    return _ts(t)


class _Goods:
    """Товары магазина: группа, артикул, название; отбор по строке «7сд, 123456, артикул»."""

    def __init__(self, shop, tokens):
        self.info = {}
        for r in db.rows("SELECT sku, offer_id, name FROM dim_product WHERE shop=? AND sku IS NOT NULL", (shop,)):
            self.info[r["sku"]] = {"offer": r["offer_id"], "name": r["name"], "key": None, "group": None}
        for r in db.rows("SELECT sku, offer_id, group_key, group_name FROM sku_groups WHERE shop=?", (shop,)):
            i = self.info.setdefault(r["sku"], {"offer": r["offer_id"], "name": None})
            i.update(key=r["group_key"], group=r["group_name"] or r["group_key"], offer=i["offer"] or r["offer_id"])
        self.skus, self.groups, self.found = (set() if tokens else None), set(), set()
        for sku, i in self.info.items() if tokens else ():
            names = {str(x).strip().lower() for x in (i["key"], i["group"]) if x}
            hit = tokens & (names | {str(sku), str(i["offer"] or "").strip().lower()})
            if hit:
                self.skus.add(sku)
                self.found |= hit
                if hit & names:
                    self.groups.add(i["key"])

    def ok(self, sku):
        return self.skus is None or sku in self.skus

    def get(self, sku):
        return self.info.get(sku) or {"offer": None, "name": None, "key": None, "group": None}


def _orders(shop, goods, t0, t1):
    """Позиции заказов за [t0, t1) по схемам из настроек → (секунды, строка)."""
    sch = config.settings()["schemes"]
    sql = """SELECT i.*, p.status p_status, p.cancel_reason, p.cluster_from, p.cluster_to, p.city, p.payment_type, p.is_premium,
             p.is_legal FROM hist_posting_item i LEFT JOIN hist_posting p ON p.shop=i.shop AND
             p.posting_number=i.posting_number WHERE i.shop=? AND i.date_msk BETWEEN ? AND ? AND i.scheme IN (%s)
             ORDER BY i.created_at, i.posting_number, i.sku""" % ",".join("?" * len(sch))
    for r in db.stream(sql, (shop, _msk(t0, "%Y-%m-%d"), _msk(t1, "%Y-%m-%d"), *sch)):
        t = _ts(r["created_at"])
        if t is not None and t0 <= t < t1 and goods.ok(r["sku"]):
            yield t, r


def _discount(price, paid):
    return round((price - paid) / price * 100, 2) if price and paid else None


def _list_rows(shop, name, goods, t0, t1):
    for t, r in _orders(shop, goods, t0, t1):
        g, q = goods.get(r["sku"]), r["quantity"] or 0
        try:
            acts = ", ".join(str(a) for a in json.loads(r["actions"] or "[]"))
        except (ValueError, TypeError):
            acts = r["actions"]
        yes = lambda v: None if v is None else ("да" if v else "нет")  # noqa: E731
        yield [_msk(t, "%Y-%m-%d"), _msk(t, "%H:%M:%S"), name, r["posting_number"], r["order_number"], g["group"],
               r["offer_id"] or g["offer"], r["sku"], r["name"] or g["name"], q, r["price"], r["customer_price"],
               _discount(r["price"], r["customer_price"]), round((r["price"] or 0) * q, 2), r["p_status"] or r["status"],
               r["cancel_reason"], r["scheme"], r["cluster_from"], r["cluster_to"], r["city"], r["payment_type"],
               yes(r["is_premium"]), yes(r["is_legal"]), acts]


class _Last:
    """Последние показания товаров на ходу времени; у ключа — сумма по его товарам и время свежего ответа."""

    def __init__(self, readings):
        self.src, self.i = sorted(readings, key=lambda r: r[0]), 0      # (время, sku, ключ, значение)
        self.cur, self.queue, self.sum, self.fresh = {}, deque(), {}, {}

    def _add(self, key, v, n):
        s = self.sum.setdefault(key, [0, 0])
        s[0] += v
        s[1] += n

    def move(self, t):
        """Учесть всё до t (не включая); → ключи, по которым были новые ответы."""
        new = set()
        while self.i < len(self.src) and self.src[self.i][0] < t:
            at, sku, key, v = self.src[self.i]
            self.i += 1
            if sku in self.cur:
                self._add(key, -self.cur[sku][1], -1)
            self.cur[sku] = (at, v)
            self._add(key, v, 1)
            self.queue.append((at, sku, key))
            self.fresh[key] = at
            new.add(key)
        while self.queue and self.queue[0][0] < t - STALE:
            at, sku, key = self.queue.popleft()
            if sku in self.cur and self.cur[sku][0] == at:
                self._add(key, -self.cur.pop(sku)[1], -1)
        return new

    def total(self, key):
        s = self.sum.get(key)
        return (s[0], _msk(self.fresh[key])) if s and s[1] else (None, None)


class _Shop:
    """Один магазин: события сложены по (ключ, промежуток), показания идут вслед за временем."""

    def __init__(self, shop, name, goods, by, blocks, t0, t1, step):
        self.shop, self.name, self.goods, self.by, self.blocks = shop, name, goods, by, blocks
        self.t0, self.t1, self.sec = t0, t1, step * 60
        self.b0, self.b1 = self.bucket(t0), self.bucket(t1 - 1)
        self.agg, self.have = {}, set()
        self.keys = {shop} if by == "shop" else set()
        if "orders" in blocks or "paid" in blocks:
            self._load_orders()
        if "returns" in blocks:
            self._load_events("hist_return", "return_date", self._ret, " AND COALESCE(type,'')!='Cancellation'")
            self._load_events("hist_return", "final_moment", self._arrived)
        if "reviews" in blocks:
            self._load_events("hist_review", "published_at", self._review)
            self._load_events("hist_question", "published_at", self._question)
        self.stock = self._load_stock() if "stock" in blocks else None
        self.prices = self._load_prices() if "prices" in blocks else None
        self.ads = self._load_ads() if "ads" in blocks else None

    def bucket(self, t):
        return int((t + MSK_SEC) // self.sec)

    def edges(self, b):
        a = b * self.sec - MSK_SEC
        return max(a, self.t0), min(a + self.sec, self.t1)

    def key(self, sku):
        return self.shop if self.by == "shop" else sku if self.by == "sku" else self.goods.get(sku)["key"]

    def _cell(self, sku, t):
        k = self.key(sku)
        self.keys.add(k)
        return self.agg.setdefault((k, self.bucket(t)), {"n": set(), "qty": 0, "sum": 0, "cancel": 0, "p": 0, "pq": 0,
                                                         "c": 0, "cq": 0, "base": 0, "ret": 0, "arr": 0, "rev": 0,
                                                         "stars": 0, "ask": 0})

    def _load_orders(self):
        for t, r in _orders(self.shop, self.goods, self.t0, self.t1):
            a, q = self._cell(r["sku"], t), r["quantity"] or 0
            i = self.goods.info.setdefault(r["sku"], self.goods.get(r["sku"]))
            i.update(name=i["name"] or r["name"], offer=i["offer"] or r["offer_id"])      # архивные — без карточки
            a["n"].add(r["posting_number"])
            a["qty"] += q
            a["sum"] += (r["price"] or 0) * q
            if "cancel" in (r["p_status"] or r["status"] or ""):
                a["cancel"] += q
            if r["price"]:
                a["p"] += r["price"] * q
                a["pq"] += q
                if r["customer_price"]:
                    a["base"] += r["price"] * q
            if r["customer_price"]:
                a["c"] += r["customer_price"] * q
                a["cq"] += q

    def _load_events(self, table, col, add, cond=""):
        if not db.rows("SELECT 1 FROM %s WHERE shop=? LIMIT 1" % table, (self.shop,)):
            return          # источника нет (подписка, не собиралось) — пусто, а не ноль
        self.have.add((table, col))
        for r in db.stream("SELECT * FROM %s WHERE shop=? AND %s>=? AND %s<?%s" % (table, col, col, cond),
                           (self.shop, config.iso(datetime.fromtimestamp(self.t0 - 86400, config.MSK))[:10],
                            config.iso(datetime.fromtimestamp(self.t1 + 86400, config.MSK))[:10] + "~")):
            t = _ts(r[col])
            if t is not None and self.t0 <= t < self.t1 and self.goods.ok(r["sku"]):
                add(self._cell(r["sku"], t), r)

    @staticmethod
    def _ret(a, r):
        a["ret"] += r["quantity"] or 0

    @staticmethod
    def _arrived(a, r):
        a["arr"] += r["quantity"] or 0

    @staticmethod
    def _review(a, r):
        a["rev"] += 1
        a["stars"] += r["rating"] or 0

    @staticmethod
    def _question(a, _r):
        a["ask"] += 1

    def _window(self):
        return (config.iso(datetime.fromtimestamp(self.t0 - STALE, config.MSK)),
                config.iso(datetime.fromtimestamp(self.t1, config.MSK)))

    def _readings(self, sql, args, mark):
        out = []
        for r in db.stream(sql, args):
            t = _ts(r["at"])
            if t is None or r["sku"] is None or not self.goods.ok(r["sku"]):
                continue
            k = self.key(r["sku"])
            out.append((t, r["sku"], k, r["v"]))
            if mark(r["v"]):
                self.keys.add(k)
        return out

    def _load_stock(self):
        a, b = self._window()
        first = db.rows("SELECT MIN(at) t FROM stock_log WHERE shop=?", (self.shop,))[0]["t"] or "9999"
        # до журнала stock_log — ежедневные снимки
        old = self._readings("SELECT sku, snapshot_at at, SUM(COALESCE(available,0)) v FROM snap_stock_cluster WHERE shop=? AND "
                             "date_msk BETWEEN ? AND ? AND snapshot_at<? GROUP BY sku, snapshot_at",
                             (self.shop, _msk(self.t0 - STALE, "%Y-%m-%d"), _msk(self.t1, "%Y-%m-%d"), first), bool)
        return _Last(old + self._readings("SELECT sku, at, COALESCE(available,0) v FROM stock_log WHERE shop=? AND at>=? AND at<?",
                                          (self.shop, a, b), bool))

    def _load_prices(self):
        days = (self.shop, _msk(self.t0 - STALE, "%Y-%m-%d"), _msk(self.t1, "%Y-%m-%d"))
        only = not self.blocks & {"stock", *EVENTS}      # выбраны одни цены — показать все товары с ценой
        q = "SELECT sku, snapshot_at at, %s v FROM %s WHERE shop=? AND date_msk BETWEEN ? AND ?"
        return [_Last([r for r in self._readings(q % (col, tab), days, lambda v: only and v) if r[3] is not None]) for col, tab in (
            ("COALESCE(NULLIF(marketing_seller_price,0), price)", "snap_price"), ("customer_price", "snap_price_details"),
            ("CASE color_index WHEN 'SUPER' THEN 4 WHEN 'GREEN' THEN 3 WHEN 'YELLOW' THEN 2 WHEN 'RED' THEN 1 "
             "WHEN 'WITHOUT_INDEX' THEN 0 END", "snap_price"))]

    def _load_ads(self):
        d0, d1 = _msk(self.t0, "%Y-%m-%d"), _msk(self.t1 - 1, "%Y-%m-%d")
        s = adalert.series(self.shop, d0, d1)
        if not s["shop"]["days"] and not s["shop"]["snaps"]:
            return {}
        out = {self.shop: s["shop"]} if self.by == "shop" else \
            {k[2:]: v for k, v in s.items() if k.startswith("g:") and (self.goods.skus is None or k[2:] in self.goods.groups)}
        self.keys |= set(out)
        self.ad_total = db.rows("SELECT MAX(date_msk) d FROM hist_ad_campaign_day WHERE shop=?", (self.shop,))[0]["d"] or ""
        self._spent = {}
        return out

    def _spend(self, key, a, b):
        """Расход за [a, b) внутри одних суток: разница «с начала дня» на концах."""
        s = self.ads.get(key)
        if not s:
            return None
        day = _msk(a, "%Y-%m-%d")
        full = day < config.now_msk().date().isoformat() and day <= self.ad_total
        m0 = int(a + MSK_SEC) % 86400 // 60
        ends = []
        for m in (m0, m0 + (b - a) / 60):
            k = (key, day, m)
            if k not in self._spent:
                self._spent[k] = adalert.spent_by(s, day, m, full)
            ends.append(self._spent[k])
        return None if None in ends else round(max(0, ends[1] - ends[0]), 2)

    def _values(self, key, b, a):
        """Показатели одной строки в порядке BLOCKS."""
        out = []
        avg = lambda s, n: round(s / n, 2) if n else None  # noqa: E731
        g = lambda k: a[k] if a else 0  # noqa: E731
        if "orders" in self.blocks:
            out += [len(a["n"]) if a else 0, g("qty"), round(g("sum"), 2), g("cancel")]
        if "paid" in self.blocks:
            out += [avg(g("p"), g("pq")), avg(g("c"), g("cq")), _discount(g("base"), g("c"))]
        if "returns" in self.blocks:
            out += [g("ret") if ("hist_return", "return_date") in self.have else None,
                    g("arr") if ("hist_return", "final_moment") in self.have else None]
        if "reviews" in self.blocks:
            rev = ("hist_review", "published_at") in self.have
            out += [g("rev") if rev else None, avg(g("stars"), g("rev")),
                    g("ask") if ("hist_question", "published_at") in self.have else None]
        if self.stock:
            out += self.stock.total(key)
        if self.prices:
            p, c, i = (x.total(key)[0] for x in self.prices)
            out += [p, c, None if i is None else COLOR[("WITHOUT_INDEX", "RED", "YELLOW", "GREEN", "SUPER")[i]]]
        if self.ads is not None:
            out.append(self._spend(key, *self.edges(b)))
        return out

    def head(self, key):
        if self.by == "shop":
            return [self.name]
        if self.by == "sku":
            i = self.goods.get(key)
            return [self.name, i["group"] or "без группы", i["offer"], key, i["name"]]
        return [self.name, self.titles.get(key) or key or "без группы"]

    def rows(self, empty):
        self.titles = {i["key"]: i["group"] for i in self.goods.info.values()}
        keys = sorted(self.keys, key=lambda k: [str(x or "") for x in self.head(k)])
        events = bool(self.blocks & set(EVENTS))
        for b in range(self.b0, self.b1 + 1):
            a, z = self.edges(b)
            new = set()
            for last in ([self.stock] if self.stock else []) + (self.prices or []):
                new |= last.move(z)
            when = [_msk(a, "%Y-%m-%d"), _msk(a, "%H:%M"), "24:00" if (z + MSK_SEC) % 86400 == 0 else _msk(z, "%H:%M")]
            for k in keys:
                cell = self.agg.get((k, b))
                v = self._values(k, b, cell)
                if empty or cell or (not events and k in new) or (self.ads is not None and v[-1]):
                    yield when + self.head(k) + v

    def size(self):
        return (self.b1 - self.b0 + 1) * len(self.keys)


def _clean(b):
    step = b.get("step") or 60
    if step != LIST:
        step = int(step)
        if step not in STEPS:
            raise ValueError("Шаг: %s минут или список заказов" % ", ".join(map(str, STEPS)))
    by, fmt = b.get("by") or "shop", b.get("format") or "xlsx"
    if by not in BY or fmt not in FORMATS:
        raise ValueError("Разбивка: shop, group или sku; формат: xlsx или csv")
    blocks = {"orders"} if step == LIST else set(["orders", "paid"] if b.get("blocks") is None else b["blocks"])
    if not blocks:
        raise ValueError("Отметьте показатели")
    if blocks - set(BLOCKS):
        raise ValueError("Нет таких показателей: %s" % ", ".join(sorted(blocks - set(BLOCKS))))
    t0, t1 = _bound(b.get("from"), "от"), _bound(b.get("to"), "до")
    if t0 >= t1:
        raise ValueError("«От» должно быть раньше «до»")
    tokens = {x.strip().lower() for x in str(b.get("goods") or "").replace(";", ",").split(",") if x.strip()}
    return step, by, fmt, blocks, t0, t1, tokens


def build(b):
    """→ {head, rows (итератор), notes, step}"""
    step, by, _fmt, blocks, t0, t1, tokens = _clean(b)
    notes = []
    now = int(config.now_utc().timestamp())
    if t0 >= now:
        raise ValueError("«От» ещё не наступило")
    t1 = min(t1, now)
    if "prices" in blocks and by != "sku":
        blocks.discard("prices")
        notes.append("Цены по снимкам — только в разбивке по товарам.")
    if "ads" in blocks and (step < 60 or by == "sku" or (tokens and by == "shop")):
        blocks.discard("ads")
        notes.append("Расход рекламы — только с шагом от часа, по всему магазину или по группам: Озон отдаёт его по "
                     "кампаниям, а снимается он раз в час.")
    if not blocks:
        raise ValueError(" ".join(notes) or "Отметьте показатели")
    names = shops.all_names()
    todo, found = [], set()
    for s in b.get("shops") or [x["code"] for x in shops.all_shops()]:
        goods = _Goods(s, tokens)
        found |= goods.found
        if not tokens or goods.skus:
            todo.append((s, names.get(s, s), goods))
    if tokens - found:
        raise ValueError("Не нашёл товар или группу: %s" % ", ".join(sorted(tokens - found)))
    parts = []
    for s, name, goods in todo:
        a, z = t0, t1
        if blocks & {"orders", "paid"}:
            until = _orders_until(s)
            first = db.rows("SELECT MIN(date_msk) d FROM hist_posting_item WHERE shop=?", (s,))[0]["d"]
            start = _bound(first, "от") if first else None
            if not until or not start or until <= a or start >= z:
                notes.append("%s: заказов за это время в базе нет%s." % (
                    name, ", собраны по %s" % _msk(until) if until else ""))
                continue
            if start > a:
                a = start
                notes.append("%s: заказы в базе с %s." % (name, first))
            if until < z:
                z = int(until)
                notes.append("%s: заказы собраны по %s." % (name, _msk(z)))
        parts.append((s, name, goods, a, z))
    if not parts:
        raise ValueError(" ".join(notes) or "Нет магазинов")
    if step == LIST:
        return {"head": LIST_HEAD, "notes": notes, "rows": (r for p in parts for r in _list_rows(*p))}
    data = [_Shop(s, name, goods, by, blocks, a, z, step) for s, name, goods, a, z in parts]
    empty = b.get("empty", True)
    n = sum(d.size() for d in data)
    if empty and n > MAX_ROWS:
        raise ValueError("Получится %s строк — это слишком много. Возьмите шаг крупнее, период короче или снимите «Пустые "
                         "промежутки»" % format(n, ",").replace(",", " "))
    own = {"shop": ["Магазин"], "group": ["Магазин", "Группа"], "sku": ["Магазин", "Группа", "Артикул", "SKU", "Товар"]}[by]
    return {"head": ["Дата", "С (МСК)", "До (МСК)"] + own + [h for k in BLOCKS if k in blocks for h in BLOCKS[k]],
            "notes": notes, "rows": (r for d in data for r in d.rows(empty))}


ABOUT = [
    "Время московское. Заказы стоят в том промежутке, когда покупатель их оформил. Отменённые входят в «Заказано»; время самой "
    "отмены Озон не отдаёт.",
    "«Платит покупатель» и скидка Озона появляются с отчётом Озона — у самых свежих заказов их может ещё не быть.",
    "Остаток и цены — последний ответ Озона к концу промежутка, не старше суток.",
    "Расход рекламы — разница снимков, которые делаются раз в час; между снимками расход разложен поровну. Пусто — рядом нет "
    "снимков. По группам — только кампании, все товары которых в одной группе.",
    "Показов, корзины и позиций здесь нет: Озон отдаёт их только по дням.",
]


def export(b):
    """Собрать файл в папку выгрузок → {file, rows, notes}."""
    fmt = _clean(b)[2]
    r = build(b)
    step = "zakazy" if b.get("step") == LIST else "%smin" % (b.get("step") or 60)
    os.makedirs(config.EXPORT_DIR, exist_ok=True)
    name = "%s_po_vremeni_%s.%s" % (config.now_msk().strftime("%Y-%m-%d_%H%M%S"), step, fmt)
    path = os.path.join(config.EXPORT_DIR, name)
    n = 0

    def counted():
        nonlocal n
        for x in r["rows"]:
            n += 1
            yield x
    try:
        if fmt == "csv":
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(r["head"])
                for x in counted():
                    w.writerow([_csv_value(v, ",") for v in x])
        else:
            xlsx.write(path, [("По времени", r["head"], counted()), ("Пояснения", ["Как читать"], [[x] for x in r["notes"] + ABOUT])])
    except BaseException:
        if os.path.exists(path):
            os.remove(path)
        raise
    return {"file": name, "rows": n, "notes": r["notes"]}
