from tests.base import DataTest

from ozondata import config, db, finance, mart, runner, shops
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
        cases = {("PayPerClick", "Оплата за клик"): "ads", ("Promotion", "Продвижение товара"): "ads",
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
        m_row = db.rows("""SELECT SUM(fin_qty) q, SUM(cogs) c FROM mart_daily_sku WHERE sku=9001
                           AND date_msk BETWEEN ? AND ?""", (d0, d1))[0]
        self.assertAlmostEqual(m_row["c"], m_row["q"] * 300, places=1)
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
        q = lambda sku: db.rows("""SELECT SUM(fin_qty) q, SUM(cogs) c, SUM(cogs_missing_qty) miss FROM mart_daily_sku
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
