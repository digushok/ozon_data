from datetime import date
from types import SimpleNamespace

from tests.base import DataTest

from ozondata import config, db, finance, lots, mart, rfbs, runner, shops
from ozondata.collectors import finance as fcol
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731
R = lambda v: {"amount": "%.2f" % v, "currency": "RUB"}  # noqa: E731


def sale(aid, day, sku, price, sign=1, extra=0.0):
    """Продажа как у настоящего Озона: цена продавца выше реализованного, покупатель платит 70 %, баллы Озона — 30 %."""
    com, logi = -price * .2, -50.0
    paid, bonus = price * .7, price * .3
    return {"accrual_id": aid, "accrued_category": "POSTING", "date": day, "unit_number": "P-%d" % aid,
            "posting": {"delivery_schema": "FBO", "products": [{
                "sku": sku, "quantity": 2,
                "commission": {"seller_price": R(sign * price * 1.5), "sale_price": R(sign * paid),
                               "sale_amount": R(sign * price), "commission": R(sign * com), "bonus": R(sign * bonus),
                               "coinvestment": R(0)},
                "delivery": {"total_accrued": R(sign * logi), "services": [{"type_id": 2, "accrued": R(sign * logi)}]}}]},
            "total_amount": R(sign * (price + com + logi) + extra)}


def posting(aid, c, delivery=None, total=0.0):
    """Начисление по отправлению с полями commission как в ответе Озона (суммы — числа)."""
    p = {"sku": 7001, "quantity": 1, "commission": {k: R(v) for k, v in c.items()}}
    if delivery is not None:
        p["delivery"] = {"total_accrued": R(delivery), "services": [{"type_id": 32, "accrued": R(delivery)}]}
    return {"accrual_id": aid, "accrued_category": "POSTING", "date": "2026-12-01",
            "posting": {"delivery_schema": "FBO", "products": [p]}, "total_amount": R(total)}


class FinanceParseTest(DataTest):
    def test_parse_and_decompose(self):
        rows = fcol.parse_day("M1", "2026-11-05", [
            sale(1, "2026-11-05", 9001, 1000),
            sale(2, "2026-11-05", 9001, 1000, sign=-1),                 # возврат
            sale(3, "2026-11-05", 9002, 500, extra=-7),                 # 7 ₽ не разложились по строкам
            {"accrual_id": 4, "accrued_category": "NON_ITEM", "date": "2026-11-05",
             "non_item_fee": {"type_id": 20, "accrued": R(-150)}, "total_amount": R(-150)},
            # отдельное начисление за логистику (обратная логистика, приём возврата): не продажа и не возврат
            {"accrual_id": 5, "accrued_category": "POSTING", "date": "2026-11-05",
             "posting": {"delivery_schema": "FBO", "products": [{"sku": 9002, "quantity": 1,
                         "delivery": {"total_accrued": R(-59), "services": [{"type_id": 59, "accrued": R(-59)}]}}]},
             "total_amount": R(-59)}])
        db.upsert("hist_accrual", rows)
        db.upsert("dim_accrual_type", [{"type_id": 20, "name": "Оплата рекламы", "bucket": fcol.bucket_of("Оплата рекламы")}])
        self.assertEqual(fcol.bucket_of("Логистика"), "logistics")
        self.assertEqual(fcol.bucket_of("Хранение товара"), "storage")
        by = finance.sku_days("M1", "2026-11-05", "2026-11-05")
        a = by[(9001, "2026-11-05")]
        self.assertEqual((round(a["revenue"], 2), a["qty"]), (0, 0))          # продажа и возврат взаимно
        b = by[(9002, "2026-11-05")]
        self.assertEqual((b["revenue"], b["commission"], b["logistics"], b["bonus"], b["qty"]),
                         (500, -100, -50 - 59, 0, 2))               # логистика без штук; баллы — внутри продажи
        self.assertAlmostEqual(b["services"], -7)                             # «прочее» — то, что не разложилось
        s = finance.summary("M1", "2026-11-05", "2026-11-05")
        lines = {l["key"]: l["amount"] for l in s["lines"]}
        self.assertEqual(lines["ads"], -150)
        self.assertTrue(s["ads_in_accruals"])
        self.assertAlmostEqual(sum(lines.values()), s["payout"], places=2)   # статьи складываются в итог
        self.assertEqual(s["no_sku"], -150)

    def test_real_accruals(self):
        """Начисления с настоящего Озона (12.2026): продажа = sale_price + bonus + coinvestment, а не seller_price;
        баллы бывают и внутри sale_amount, и снаружи; статьи складываются в итог без остатка в «прочем»."""
        rows = fcol.parse_day("M1", "2026-12-01", [
            # баллы внутри sale_amount: итог = sale_amount + комиссия + логистика
            posting(1, {"seller_price": 1499, "sale_price": 523.52, "sale_amount": 1499, "bonus": 970.24,
                        "coinvestment": 5.24, "commission": -704.53, "sale_commission": -704.53}, -80.51, 713.96),
            # баллы снаружи, цена продавца до акции 777: итог = sale_amount + баллы + комиссия + логистика
            posting(2, {"seller_price": 777, "sale_price": 262.54, "sale_amount": 262.54, "bonus": 152.92,
                        "coinvestment": 0, "commission": -3.65}, -83.63, 328.18),
            # возврат: соинвестирование внутри sale_amount, баллы снаружи
            posting(3, {"seller_price": -1319, "sale_price": -549.52, "sale_amount": -555.02, "bonus": -763.98,
                        "coinvestment": -5.5, "commission": 619.93}, None, -699.07)])
        db.upsert("hist_accrual", rows)
        a = finance.sku_days("M1", "2026-12-01", "2026-12-01")[(7001, "2026-12-01")]
        self.assertAlmostEqual(a["revenue"], 1499 + 415.46 - 1319, places=2)
        self.assertAlmostEqual(a["services"], 0, places=2)
        self.assertAlmostEqual(a["bonus"], 0, places=2)
        self.assertEqual(a["qty"], 1)
        s = finance.summary("M1", "2026-12-01", "2026-12-01")
        self.assertAlmostEqual(s["payout"], 713.96 + 328.18 - 699.07, places=2)

    def test_buckets_by_description(self):
        """Озон отдаёт в name английский код, статья — по русскому описанию; реклама не уходит в «прочее»."""
        cases = {("PayPerClick", "Оплата за клик"): "ads", ("X", "Продвижение с оплатой за заказ"): "ads", ("Promotion", "Продвижение товара"): "ads",
                 ("Logistic", "Логистика"): "logistics", ("ReturnFlowLogistic", "Обратная логистика"): "logistics",
                 ("Placement", "Размещение товаров на складах Ozon"): "storage",
                 ("BrandCommission", "Продвижение бренда"): "services", ("Acquiring", "Эквайринг"): "services",
                 ("CustomerReviews", "Подписка Управление отзывами"): "services"}
        for (n, d), b in cases.items():
            self.assertEqual(fcol.bucket_of(n, d), b, d)
        # в базе тип уже записан со старой статьёй «прочее» — считаем по описанию заново
        db.upsert("dim_accrual_type", [{"type_id": 41, "name": "PayPerClick", "description": "Оплата за клик",
                                        "bucket": "services"}])
        db.upsert("hist_accrual", fcol.parse_day("M1", "2026-12-02", [
            {"accrual_id": 9, "accrued_category": "NON_ITEM", "date": "2026-12-02",
             "non_item_fee": {"type_id": 41, "accrued": R(-500)}, "total_amount": R(-500)}]))
        s = finance.summary("M1", "2026-12-02", "2026-12-02")
        self.assertTrue(s["ads_in_accruals"])
        self.assertEqual(s["perf_ads"], 0)          # реклама уже в начислениях — из кабинета второй раз не вычитаем
        self.assertEqual({l["key"]: l["amount"] for l in s["lines"]}["ads"], -500)


class FinanceRunTest(DataTest):
    def test_collect_profit_and_tax(self):
        self.add_shops(1)
        m = MockOzon()
        r = runner.run("M1", "products,finance", opener=m, sleep=NOSLEEP)
        self.assertEqual(r["status"], "ok", r["summary"])
        days = db.rows("SELECT COUNT(*) n FROM fin_days")[0]["n"]
        self.assertEqual(days, 365)
        self.assertTrue(db.rows("SELECT 1 FROM dim_accrual_type WHERE bucket='storage'"))
        # постранично: за день больше 5 начислений — все на месте
        day = db.rows("SELECT date_msk FROM fin_days ORDER BY date_msk DESC LIMIT 1")[0]["date_msk"]
        self.assertEqual(db.rows("SELECT COUNT(DISTINCT accrual_id) n FROM hist_accrual WHERE date_msk=?", (day,))[0]["n"],
                         len(m.accruals_of(day)))
        # второй сбор — только последние дни
        m.calls.clear()
        runner.run("M1", "finance", opener=m, sleep=NOSLEEP)
        n = sum(1 for c in m.calls if c == "/v1/finance/accrual/by-day")
        self.assertLess(n, 60)
        d0, d1 = "2026-11-01", "2026-11-30"
        # без себестоимости и налога прибыль = перечислено
        s = finance.summary("M1", d0, d1)
        self.assertGreater(s["cogs_missing_qty"], 0)
        self.assertEqual(s["cogs_missing_skus"], [9001, 9002, 9003])   # товары, а не штуки
        self.assertEqual(s["net"], s["payout"])
        # проданный SKU, которого уже нет в справочнике (старая карточка), тоже можно заполнить
        db.connect().execute("DELETE FROM dim_sku WHERE shop='M1' AND sku=9003")
        lst = {x["sku"]: x for x in finance.cost_list("M1")}
        self.assertIn(9003, lst)
        self.assertGreater(lst[9003]["sold"], 0)
        self.assertEqual(len(lst), len(finance.cost_list("M1")))
        # себестоимость и налог 6 % с выручки
        finance.set_costs("M1", [{"sku": 9001, "cost": "300"}, {"sku": 9002, "cost": 310}, {"sku": 9003, "cost": "250,5"}])
        shops.set_tax("M1", {"mode": "income", "rate": 6})
        finance.rebuild_mart("M1")
        s = finance.summary("M1", d0, d1)
        rev = s["lines"][0]["amount"]
        self.assertEqual((s["cogs_missing_qty"], s["cogs_missing_skus"]), (0, []))
        self.assertEqual({x["sku"]: x["cost"] for x in finance.cost_list("M1")}[9003], 250.5)
        self.assertAlmostEqual(s["tax"], rev * .06, places=1)
        self.assertAlmostEqual(s["net"], s["payout"] - s["cogs"] - s["tax"], places=1)
        m_row = db.rows("""SELECT SUM(fin_qty + fin_returned_qty + COALESCE(disposed_qty, 0)) q, SUM(cogs) c FROM mart_daily_sku WHERE sku=9001
                           AND date_msk BETWEEN ? AND ?""", (d0, d1))[0]
        self.assertAlmostEqual(m_row["c"], m_row["q"] * 300, places=1)      # карта памяти: возврат и списание — потеря
        shops.set_tax("M1", {"mode": "income", "rate": 6, "vat": 5})
        s = finance.summary("M1", d0, d1)
        self.assertAlmostEqual(s["vat"], rev * 5 / 105, places=1)
        self.assertAlmostEqual(s["tax"], (rev - s["vat"]) * .06, places=1)
        self.assertAlmostEqual(s["net"], s["payout"] - s["cogs"] - s["vat"] - s["tax"], places=1)
        # налог с прибыли с минимальным налогом и НДС
        shops.set_tax("M1", {"mode": "profit", "rate": 15, "min_rate": 1, "vat": 5})
        s = finance.summary("M1", d0, d1)
        self.assertAlmostEqual(s["vat"], rev * 5 / 105, places=1)
        self.assertAlmostEqual(s["tax"], max(max(s["profit_before_tax"], 0) * .15, (rev - s["vat"]) * .01), places=1)
        items = finance.by_items("M1", d0, d1, "sku")
        self.assertEqual({r["item"] for r in items}, {9001, 9002, 9003})
        # прибыль за 1 шт — и по товарам, и по группам; без продаж (только возвраты) — пусто
        for r in items + finance.by_items("M1", d0, d1, "group"):
            self.assertGreater(r["qty"], 0)
            self.assertAlmostEqual(r["unit_profit"], r["profit"] / r["qty"], places=2)
        db.connect().execute("UPDATE mart_daily_sku SET fin_qty=0 WHERE shop='M1' AND sku=9001")
        no_qty = {r["item"]: r["unit_profit"] for r in finance.by_items("M1", d0, d1, "sku")}
        self.assertIsNone(no_qty[9001])
        self.assertIsNotNone(no_qty[9002])
        # показатель в «Аналитике»
        ser = mart.series("M1", "profit", d0, d1)
        self.assertTrue(ser)

    def test_tax_validation(self):
        self.add_shops(1)
        with self.assertRaises(ValueError):
            shops.set_tax("M1", {"mode": "x"})
        with self.assertRaises(ValueError):
            shops.set_tax("M1", {"mode": "income", "rate": 150})
        t = shops.set_tax("M1", {"mode": "income", "rate": "6,5"})
        self.assertEqual(t["rate"], 6.5)
        self.assertEqual(shops.public(shops.get("M1"))["tax"]["rate"], 6.5)
        with self.assertRaises(ValueError):
            finance.set_costs("M1", [{"sku": 1, "cost": -5}])


class CabinetCostTest(DataTest):
    def test_cost_from_cabinet(self):
        """Себестоимость из ЛК (net_price в ценах) идёт в прибыль, если не вписана вручную; ручная главнее."""
        self.add_shops(1)
        m = MockOzon()
        r = runner.run("M1", "products,prices,finance", opener=m, sleep=NOSLEEP)
        self.assertEqual(r["status"], "ok", r["summary"])
        cab = {x["sku"]: x["cost"] for x in db.rows("SELECT sku, cost FROM dim_cost_cabinet WHERE shop='M1'")}
        self.assertEqual(cab, {9001: 280, 9002: None, 9003: 150, 9004: None})
        self.assertEqual(finance.costs("M1"), {9001: 280, 9003: 150})
        d0, d1 = "2026-11-01", "2026-11-30"
        q = lambda sku: db.rows("""SELECT SUM(fin_qty + fin_returned_qty + COALESCE(disposed_qty, 0)) q, SUM(cogs) c, SUM(cogs_missing_qty) miss FROM mart_daily_sku
                                   WHERE shop='M1' AND sku=? AND date_msk BETWEEN ? AND ?""", (sku, d0, d1))[0]  # noqa: E731
        a = q(9001)
        self.assertGreater(a["q"], 0)
        self.assertAlmostEqual(a["c"], a["q"] * 280, places=1)
        self.assertEqual(q(9002)["c"], 0)
        # ручная главнее
        finance.set_costs("M1", [{"sku": 9001, "cost": 300}])
        self.assertEqual(finance.costs("M1")[9001], 300)
        lst = {x["sku"]: x for x in finance.cost_list("M1")}
        self.assertEqual((lst[9001]["cost"], lst[9001]["cabinet_cost"]), (300, 280))
        self.assertIsNone(lst[9002]["cabinet_cost"])
        # без изменений в ЛК — пересчёта нет; изменили — прибыль пересчитана за все дни
        self.assertFalse(finance.sync_cabinet_costs("M1"))
        finance.set_costs("M1", [{"sku": 9001, "cost": ""}])
        m.NET_PRICE = {101: 250}
        runner.run("M1", "prices", opener=m, sleep=NOSLEEP)
        self.assertEqual(finance.costs("M1"), {9001: 250})
        a = q(9001)
        self.assertAlmostEqual(a["c"], a["q"] * 250, places=1)
        self.assertEqual(q(9003)["c"], 0)


class ProfitAuditTest(DataTest):
    """Проверка чистой прибыли (2.13.0): реклама без продаж, штуки, возвраты карт и флешек, списания, база налога."""
    D = "2026-12-01"

    def setUp(self):
        super().setUp()
        self.add_shops(1)

    def load(self, acc, day=D):
        db.upsert("hist_accrual", fcol.parse_day("M1", day, acc))
        db.upsert("fin_days", [{"shop": "M1", "date_msk": day, "revision": "a", "mart_pending": 0}])

    def goods(self, sku=7001, name="Геймпад", group="ДЖ1", cost=100):
        db.upsert("dim_sku", [{"shop": "M1", "sku": sku, "product_id": sku, "offer_id": str(sku)}])
        db.upsert("dim_product", [{"shop": "M1", "product_id": sku, "sku": sku, "name": name}])
        db.upsert("sku_groups", [{"shop": "M1", "sku": sku, "group_key": group}])
        if cost is not None:
            db.upsert("dim_cost", [{"shop": "M1", "sku": sku, "cost": cost}])

    def dispose(self, *rows):
        db.upsert("hist_disposal", [dict({"shop": "M1", "row_key": str(i), "date_msk": self.D, "sku": 7001, "quantity": 1},
                                         **r) for i, r in enumerate(rows)])

    def one(self, sku=7001, day=D):
        return db.rows("SELECT * FROM mart_daily_sku WHERE shop='M1' AND sku=? AND date_msk=?", (sku, day))[0]

    SALE = {"seller_price": 500, "sale_price": 300, "sale_amount": 300, "bonus": 200, "coinvestment": 0, "commission": -100}
    BACK = {k: -v for k, v in SALE.items()}

    def pair(self, back=True):
        a = [dict(posting(1, self.SALE, -50, 350), unit_number="P-1")]
        if back:
            a.append(dict(posting(2, self.BACK, None, -400), unit_number="P-1"))
        return a

    def check_sum(self):
        """Строки товаров + «вне товаров» = чистая прибыль отчёта."""
        s = finance.summary("M1", self.D, self.D)
        items = finance.by_items("M1", self.D, self.D, "sku")
        out = finance.outside(s, items)
        self.assertAlmostEqual(sum(r["profit"] for r in items) + out["profit"], s["net"], places=1)
        self.assertAlmostEqual(out["fees"] + out["ads"] + out["tax"], out["profit"], places=1)
        for r in items:
            self.assertAlmostEqual(r["payout"] - r["ads"] - r["cogs"] - r["vat"] - r["tax"], r["profit"], places=1)
        return s, items, out

    def test_ads_without_accruals(self):
        self.goods()
        self.load([{"accrual_id": 9, "accrued_category": "NON_ITEM", "date": self.D,
                    "non_item_fee": {"type_id": 52, "accrued": R(-33)}, "total_amount": R(-33)}])
        db.upsert("hist_ad_sku_day", [{"shop": "M1", "date_msk": d, "campaign_id": "1", "sku": 7001, "expense": 70}
                                      for d in (self.D, "2026-12-02")])
        mart.rebuild("M1", self.D, "2026-12-02")
        self.assertEqual(self.one()["profit"], -70)
        self.assertIsNone(self.one(day="2026-12-02")["profit"])        # начисления за день ещё не загружены
        s, items, out = self.check_sum()
        self.assertEqual((items[0]["ads"], items[0]["profit"], out["fees"], s["net"]), (70, -70, -33, -103))
        self.assertEqual(finance.summary("M1", self.D, "2026-12-02")["perf_ads"], 70)
        finance.rebuild_mart("M1")
        self.assertEqual(self.one()["profit"], -70)

    def test_ads_from_accruals_without_cabinet(self):
        self.goods()
        db.upsert("dim_accrual_type", [{"type_id": 41, "name": "PayPerClick", "description": "Оплата за клик"}])
        self.load(self.pair(False) + [{"accrual_id": 5, "accrued_category": "ITEM", "date": self.D, "item_fees": {"fees": [
            {"sku": 7001, "quantity": 1, "fees": [{"type_id": 41, "accrued": R(-40)}]}]}, "total_amount": R(-40)}])
        mart.rebuild("M1", self.D, self.D)
        self.assertEqual(self.one()["profit"], 350 - 100 - 40)
        _, items, out = self.check_sum()
        self.assertEqual((items[0]["ads"], out["profit"]), (40, 0))

    def test_same_sku_twice_and_unit_price(self):
        self.goods()
        a = posting(1, self.SALE, -50, 700)
        a["posting"]["products"] *= 2                                    # один SKU двумя строками
        b = posting(2, self.SALE, -50, 850)                              # 2 шт, цена и баллы — за штуку
        b["posting"]["products"][0]["quantity"] = 2
        self.load([a, b])
        x = finance.sku_days("M1", self.D, self.D)[(7001, self.D)]
        self.assertEqual((x["qty"], x["revenue"], x["points"]), (4, 2000, 800))
        self.assertAlmostEqual(x["services"], 0)
        # цена сразу за все штуки — ничего не умножается
        self.load([dict(b, accrual_id=3, total_amount=R(350))])
        x = finance.sku_days("M1", self.D, self.D)[(7001, self.D)]
        self.assertEqual((x["qty"], x["revenue"]), (6, 2500))

    def test_return_and_disposal(self):
        cases = [  # (группа, возврат денег, списано по отправлению, со склада) → штук в себестоимости
            ("ДЖ1", False, 0, 0, 1), ("ДЖ1", True, 0, 0, 0), ("ДЖ1", True, 1, 0, 1), ("ДЖ1", False, 1, 0, 1),
            ("ДЖ1", True, 1, 3, 4),
            ("12микро", False, 0, 0, 1), ("12микро", True, 0, 0, 1), ("12микро", True, 1, 0, 1),
            ("1юсб", True, 1, 2, 3)]
        for group, back, by_post, stock, units in cases:
            with self.subTest(group=group, back=back, by_post=by_post, stock=stock):
                for t in ("hist_accrual", "hist_disposal", "mart_daily_sku"):
                    db.connect().execute("DELETE FROM " + t)
                self.goods(group=group)
                self.load(self.pair(back))
                rows = ([{"posting_number": "P-1"}] if by_post else []) + ([{"quantity": stock}] if stock else [])
                if rows:
                    self.dispose(*rows)
                mart.rebuild("M1", self.D, self.D)
                m = self.one()
                self.assertEqual((m["cogs"], m["fin_qty"], m["disposed_qty"]), (units * 100, 0 if back else 1, by_post + stock))
                self.assertEqual(m["profit"], (-50 if back else 350) - units * 100)
                self.check_sum()
                finance.rebuild_mart("M1")
                self.assertEqual(self.one()["cogs"], units * 100)

    def test_cancelled_then_disposed(self):
        """Отмена: продажи не было, штуку утилизировали — себестоимость вычитается и у карт, и частями в разные дни."""
        self.goods(group="8сд")
        self.load([], self.D)
        self.load([], "2026-12-02")
        self.dispose({"posting_number": "P-9"}, {"posting_number": "P-9", "date_msk": "2026-12-02", "quantity": 2})
        mart.rebuild("M1", self.D, "2026-12-02")
        self.assertEqual((self.one()["cogs"], self.one(day="2026-12-02")["cogs"]), (100, 200))
        # без себестоимости — в предупреждении
        db.connect().execute("DELETE FROM dim_cost")
        mart.rebuild("M1", self.D, "2026-12-02")
        s = finance.summary("M1", self.D, "2026-12-02")
        self.assertEqual((s["cogs_missing_qty"], s["cogs_missing_skus"], s["disposed_qty"]), (3, [7001], 3))

    def test_kind(self):
        for i, (name, group, loss) in enumerate([
                ("Карта памяти microSD 64 ГБ", "2026-10", True), ("USB-флешка 32 ГБ", None, True),
                ("Флеш-накопитель", None, True), ("что угодно", "10юсб", True), ("что угодно", "9микро", True),
                ("Видеоняня с картой памяти 64 ГБ", "няня", False), ("Повербанк 2 USB", "2повер5000", False),
                ("Микрофон", "2 микрофона", False)]):
            self.goods(sku=100 + i, name=name, group=group, cost=None)
            self.assertEqual(100 + i in finance.return_is_loss("M1"), loss, (name, group))

    def test_disposal_fee(self):
        self.assertEqual(fcol.bucket_of("Disposal", "Утилизация возвратов"), "disposal")
        self.goods()
        db.upsert("dim_accrual_type", [{"type_id": 77, "name": "Disposal", "description": "Утилизация товара"}])
        self.load([{"accrual_id": 5, "accrued_category": "ITEM", "date": self.D, "item_fees": {"fees": [
            {"sku": 7001, "quantity": 2, "fees": [{"type_id": 77, "accrued": R(-30)}]}]}, "total_amount": R(-30)}])
        self.dispose({"quantity": 2, "disposal_fee": 30})
        mart.rebuild("M1", self.D, self.D)
        s, items, _ = self.check_sum()
        self.assertEqual({l["key"]: l["amount"] for l in s["lines"]}["disposal"], -30)
        self.assertEqual((s["net"], items[0]["profit"], items[0]["disposed"]), (-230, -230, 2))   # плата — один раз

    def test_tax_base(self):
        self.goods()
        self.load(self.pair(False))
        for base, rev in (("all", 500), ("paid", 300)):
            shops.set_tax("M1", {"mode": "income", "rate": 6, "vat": 5, "base": base})
            mart.rebuild("M1", self.D, self.D)
            s, items, _ = self.check_sum()
            self.assertEqual((s["tax_base"], s["points"]), (rev, 200))
            self.assertAlmostEqual(s["vat"], rev * 5 / 105, places=2)
            self.assertAlmostEqual(items[0]["tax"], (rev - rev * 5 / 105) * .06, places=2)
            self.assertAlmostEqual(s["net"], 350 - 100 - s["vat"] - s["tax"], places=2)
        self.assertEqual(shops.set_tax("M1", {"mode": "income"})["base"], "all")
        with self.assertRaises(ValueError):
            shops.set_tax("M1", {"mode": "income", "base": "x"})

    def test_minimal_tax_goes_outside(self):
        self.goods(cost=1000)
        self.load(self.pair(False))
        shops.set_tax("M1", {"mode": "profit", "rate": 15, "min_rate": 1})
        mart.rebuild("M1", self.D, self.D)
        s, _, out = self.check_sum()
        self.assertEqual(s["tax"], 5)
        self.assertNotEqual(out["tax"], 0)

    def test_removed_accrual(self):
        self.goods()
        self.load(self.pair(False))
        mart.rebuild("M1", self.D, self.D)
        self.assertEqual(self.one()["profit"], 250)
        db.connect().execute("DELETE FROM hist_accrual")
        mart.rebuild("M1", self.D, self.D)
        self.assertIsNone(self.one()["profit"])

    # ---- rFBS не учитывается целиком: вместе с продажей уходит и итог начисления (2.17.2) ----
    def api(self):
        rf = dict(posting(2, self.SALE, None, 400), unit_number="R-1")
        rf["posting"] = dict(rf["posting"], delivery_schema="rFBS")                 # обычный товар, но продан по rFBS
        only = posting(3, self.SALE, None, 400)
        only["posting"]["products"][0]["sku"] = 7009                                # товар «только rFBS»
        mixed = {"accrual_id": 4, "accrued_category": "ITEM", "date": self.D, "item_fees": {"fees": [
            {"sku": s, "quantity": 1, "fees": [{"type_id": 46, "accrued": R(-v)}]} for s, v in ((7001, 5), (7009, 7))]},
            "total_amount": R(-12)}
        return [posting(1, self.SALE, -50, 350), rf, only, mixed]

    def test_total_goes_with_the_sale(self):
        rows = rfbs.keep_accruals("M1", fcol.parse_day("M1", self.D, self.api()), {7009})
        self.assertEqual({r["accrual_id"]: r["amount"] for r in rows if r["line"] == "total"}, {1: 350, 4: -5})
        self.assertEqual({r["sku"] for r in rows}, {None, 7001})
        self.assertEqual(len(rfbs.keep_accruals("M1", rows, set())), len(rows))

    def test_profit_and_purge(self):
        self.goods()
        self.goods(sku=7009, cost=None)
        self.load([a for a in self.api() if a["accrual_id"] != 2])
        db.connect().execute("UPDATE dim_product SET rfbs_only=1 WHERE product_id=7009")
        rfbs.purge("M1")                                                            # товар стал «только rFBS»
        mart.rebuild("M1", self.D, self.D)
        s, _, _ = self.check_sum()
        self.assertEqual((s["payout"], s["net"]), (345, 245))                       # 350 − 5 − себестоимость 100
        rev = db.rows("SELECT revision FROM fin_days")[0]["revision"]
        rfbs.purge("M1")
        self.assertEqual(db.rows("SELECT revision FROM fin_days")[0]["revision"], rev)   # убирать больше нечего

    def test_old_rows_are_reloaded(self):
        """До 2.17.2 от товара «только rFBS» оставался итог — такие дни сбор берёт заново, остальные нет."""
        for d in (self.D, "2026-10-01", "2026-10-02"):
            self.load([dict(a, accrual_id=int(d[8:]) * 1000 + int(d[5:7]) * 10 + i, date=d) for i, a in
                       enumerate([self.api()[0]] + ([self.api()[2]] if d == "2026-10-01" else []))], d)
        db.connect().execute("DELETE FROM hist_accrual WHERE date_msk='2026-10-01' AND sku=7009")
        self.assertEqual(rfbs.recheck_accruals("M1"), 1)
        todo = fcol.days_to_load("M1", date(2027, 1, 1), {})
        self.assertIn("2026-10-01", todo)
        self.assertNotIn("2026-10-02", todo)


class DatedTest(ProfitAuditTest):
    """Ставки налога «действует с»: прошлые дни считаются по прежним (2.18.0)."""
    D2 = "2026-12-02"

    def two_days(self):
        self.goods()
        for i, d in enumerate((self.D, self.D2)):
            self.load([dict(posting(i + 1, self.SALE, -50, 350), date=d)], d)

    def profits(self):
        return [self.one(day=d)["profit"] for d in (self.D, self.D2)]

    def report(self):
        s = finance.summary("M1", self.D, self.D2)
        items = finance.by_items("M1", self.D, self.D2, "sku")
        self.assertAlmostEqual(sum(r["profit"] for r in items) + finance.outside(s, items)["profit"], s["net"], places=1)
        return s

    def test_tax_from_date(self):
        self.two_days()
        shops.set_tax("M1", {"mode": "income", "rate": 6})
        shops.set_tax("M1", {"mode": "income", "rate": 10, "vat": 5, "from": self.D2})
        mart.rebuild("M1", self.D, self.D2)
        s = self.report()
        self.assertEqual([self.one()["tax"], self.one(day=self.D2)["tax"]], [30, round((500 - 500 * 5 / 105) * .1, 2)])
        self.assertEqual((s["tax"], s["vat"]), (round(30 + self.one(day=self.D2)["tax"], 2), round(500 * 5 / 105, 2)))
        self.assertEqual([x["from"] for x in s["taxes"]], [self.D, self.D2])
        self.assertAlmostEqual(s["net"], sum(self.profits()), places=1)
        # начальные ставки меняются отдельно, новые с даты остаются; перенос даты и удаление
        shops.set_tax("M1", {"mode": "income", "rate": 1})
        t = shops.set_tax("M1", {"mode": "income", "rate": 10, "from": "2027-01-01", "was": self.D2})
        self.assertEqual((t["rate"], [p["from"] for p in t["periods"]]), (1, ["2027-01-01"]))
        self.assertNotIn("periods", shops.set_tax("M1", {"delete": "2027-01-01"}))
        with self.assertRaises(ValueError):
            shops.set_tax("M1", {"mode": "income", "from": "1 января"})

    def test_minimal_tax_by_periods(self):
        self.two_days()
        finance.set_costs("M1", [{"sku": 7001, "cost": 1000}])
        shops.set_tax("M1", {"mode": "profit", "rate": 15, "min_rate": 1})
        shops.set_tax("M1", {"mode": "profit", "rate": 15, "min_rate": 3, "from": self.D2})
        mart.rebuild("M1", self.D, self.D2)
        self.assertEqual(self.report()["tax"], 5 + 15)


class SupplyCostTest(ProfitAuditTest):
    """Себестоимость по поставкам: проданное списывается по очереди (2.19.0)."""
    D2, D3 = "2026-12-02", "2026-12-03"

    def supply(self, oid, day, qty, cost=None, state="COMPLETED"):
        db.upsert("hist_supply_order", [{"shop": "M1", "order_id": oid, "supply_id": 1, "order_number": str(oid),
                                         "state": state, "accepted_date": day}])
        db.upsert("hist_supply_order_item", [{"shop": "M1", "order_id": oid, "supply_id": 1, "sku": 7001,
                                              "qty_declared": qty, "qty_accepted": qty}])
        if cost is not None:
            lots.save("M1", [{"order_id": oid, "sku": 7001, "cost": cost}])

    def sell(self, day, aid, back=False):
        self.load([dict(posting(aid, self.BACK if back else self.SALE, None, -400 if back else 400), date=day,
                        unit_number="P-%d" % aid)], day)

    def cogs(self, *days):
        mart.rebuild("M1", self.D, self.D3)
        return [self.one(day=d)["cogs"] for d in days]

    def test_queue(self):
        self.goods(cost=100)
        db.upsert("snap_stock_cluster", [{"shop": "M1", "date_msk": "2026-11-30", "sku": 7001, "cluster_id": 1,
                                          "warehouse_id": 1, "available": 1}])
        for d, aid in ((self.D, 1), (self.D2, 2), (self.D3, 3)):
            self.sell(d, aid)
        self.assertEqual(self.cogs(self.D, self.D2, self.D3), [100, 100, 100])     # цен в поставках нет
        self.supply(5, self.D, 1, 200)
        self.supply(6, self.D2, 5, 300)
        # старый остаток (1 шт по обычной) → поставка по 200 → поставка по 300
        self.assertEqual(self.cogs(self.D, self.D2, self.D3), [100, 200, 300])
        finance.rebuild_mart("M1")
        self.assertEqual(self.one(day=self.D3)["cogs"], 300)
        o = lots.listing("M1", finance.costs("M1"))
        self.assertEqual([(x["order_id"], x["items"][0]["used"]) for x in o], [(6, 300), (5, 200)])
        lots.save("M1", [{"order_id": 6, "sku": 7001, "cost": ""}])               # без своей цены — как у прошлой
        self.assertEqual(self.cogs(self.D3), [200])

    def test_return_and_waiting_supply(self):
        self.goods(cost=100)
        self.supply(5, self.D, 1, 200)
        self.supply(6, self.D3, 5, 300)
        self.supply(7, self.D, 5, 900, state="IN_TRANSIT")                           # ещё не доехала
        self.sell(self.D, 1)
        self.sell(self.D2, 2, back=True)
        self.sell(self.D3, 3)
        self.assertEqual(self.cogs(self.D, self.D2, self.D3), [200, -200, 200])     # вернулась и продана снова
        db.connect().execute("UPDATE sku_groups SET group_key='12микро'")           # у карт возврат — потеря
        self.assertEqual(self.cogs(self.D, self.D2, self.D3), [200, 0, 300])
        self.assertEqual(self.one(day=self.D2)["cogs_returns"], 200)


class DisposalCollectTest(DataTest):
    def test_collect_and_replace(self):
        self.add_shops(1)
        r = runner.run("M1", "products,disposals", opener=MockOzon(), sleep=NOSLEEP)
        self.assertEqual(r["status"], "ok", r["summary"])
        n = db.rows("SELECT COUNT(*) n, COUNT(DISTINCT date_msk) d FROM hist_disposal")[0]
        self.assertGreater(n["n"], 30)
        self.assertEqual(n["n"], n["d"])                      # дни на стыке кусков не задвоены
        runner.run("M1", "disposals", opener=MockOzon(), sleep=NOSLEEP)
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM hist_disposal")[0]["n"], n["n"])

    def pages(self, base):
        """Страницы с нуля или с единицы, 250 строк, среди них одинаковые."""
        data = [{"date": "2026-12-05T10:00:00Z", "sku": 1 + i % 5, "quantity": 1, "delivery_schema": "FBO",
                 "dispose_reason": "OZON_LOSS", "posting_number": ""} for i in range(250)]
        data = [dict(x, supply_id=i // 10) for i, x in enumerate(data)]

        def post(path, body, **kw):
            k = body["page"] - base
            return {"items": data[k * 99:(k + 1) * 99] if k >= 0 else []}
        return SimpleNamespace(seller=SimpleNamespace(post=post))

    def test_pages_and_duplicates(self):
        from ozondata.collectors import disposals
        for base in (0, 1):
            items = disposals._pages(self.pages(base), "FBO", date(2026, 12, 1), date(2026, 12, 30))
            self.assertEqual(len(items), 250, base)
            rows = disposals.parse("M1", items)
            self.assertEqual(len({x["row_key"] for x in rows}), 250)
