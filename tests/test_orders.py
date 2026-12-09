from tests.base import DataTest
from ozondata import config, db, mart, runner, shops
from ozondata.collectors import orders
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731


class SchemesTest(DataTest):
    def setUp(self):
        super().setUp()
        self.add_shops(1)
        shops.set_caps("M1", {"seller": True, "premium_pro": True, "analytics_full": True})

    def _skus(self):
        d = config.now_msk().date().isoformat()
        s = mart.series("M1", "revenue", "2000-01-01", d, schemes=config.settings()["schemes"])
        return {i["sku"] for i in s["items"]}, s

    def test_default_fbo_only(self):
        self.assertEqual(config.settings()["schemes"], ["FBO"])
        runner.run("M1", "products,prices,analytics", opener=MockOzon(), sleep=NOSLEEP)
        skus, s = self._skus()
        self.assertEqual(skus, {9001, 9002, 9003, 9004})       # заказов ещё нет — фильтр не применяется
        self.assertEqual(s["schemes_unknown"], ["M1"])
        runner.run("M1", "orders", opener=MockOzon(), sleep=NOSLEEP)
        self.assertEqual({r["scheme"] for r in db.rows("SELECT DISTINCT scheme FROM hist_posting_item")}, {"FBO"})
        first = db.rows("SELECT MIN(date_msk) d FROM hist_posting_item")[0]["d"]
        self.assertLess(first, (config.now_msk().date().replace(day=1)).isoformat())  # первый сбор — за год
        skus, s = self._skus()
        self.assertEqual(skus, {9001, 9002, 9003})             # повербанк по FBO не продавался
        self.assertEqual(s["schemes_unknown"], [])
        self.assertTrue(all(g["count"] <= 3 for g in s["groups"]))

    def test_fbs_without_rfbs(self):
        # rFBS программа не учитывает: из настроек выбрасывается, отправления rFBS не сохраняются
        self.assertEqual(config.save_settings({"schemes": ["FBS", "rFBS"]})["schemes"], ["FBS"])
        runner.run("M1", "products,prices,analytics,orders", opener=MockOzon(), sleep=NOSLEEP)
        by = {(r["scheme"], r["sku"]) for r in db.rows("SELECT DISTINCT scheme, sku FROM hist_posting_item")}
        self.assertEqual(by, {("FBS", 9004)})
        skus, _ = self._skus()
        self.assertEqual(skus, {9004})
        self.assertEqual(config.save_settings({"schemes": ["rFBS"]})["schemes"], ["FBO"])

    def test_settings_validation(self):
        self.assertEqual(config.save_settings({"schemes": ["XYZ"]})["schemes"], ["FBO"])
        self.assertEqual(orders.fbs_scheme({"tpl_integration_type": "3pl_tracking"}), "rFBS")
        self.assertEqual(orders.fbs_scheme({"tpl_integration_type": "ozon"}), "FBS")


class ReportTest(DataTest):
    """Отчёт заказов «как в ЛК»: оплата, Premium, скидка, комиссия — и показатели витрины."""

    def setUp(self):
        super().setUp()
        self.add_shops(1)

    def test_posting_fields(self):
        heads, items = orders.parse("M1", [{
            "posting_number": "1-1", "order_number": "1", "order_id": 7, "created_at": "2026-11-30T22:30:00Z",
            "status": "delivered",
            "analytics_data": {"payment_type_group_name": "автосписание с карты Ozon Банка при выдаче",
                               "is_premium": True, "city": "Казань", "warehouse_name": "Казань_РФЦ"},
            "financial_data": {"cluster_to": "Казань", "products": [
                {"product_id": 9001, "old_price": 1400, "price": 1000, "payout": 810,
                 "commission": {"amount": 190, "percent": 19}, "actions": [{"title": "Скидка 30%"}]}]},
            "products": [{"sku": 9001, "quantity": 2, "price": {"amount": "1000.00"}}]}], lambda p: "FBO")
        h, i = heads[0], items[0]
        self.assertEqual((h["date_msk"], h["is_ozon_bank"], h["is_premium"], h["city"], h["amount"], h["items"]),
                         ("2026-12-01", 1, 1, "Казань", 2000, 2))
        self.assertEqual((i["old_price"], i["commission_amount"], i["payout"], i["actions"]),
                         (1400, 190, 810, '["Скидка 30%"]'))
        self.assertEqual(orders.is_ozon_bank("картой онлайн"), 0)

    def test_mart_metrics(self):
        runner.run("M1", "products,orders", opener=MockOzon(), sleep=NOSLEEP)
        self.assertGreater(db.rows("SELECT COUNT(*) n FROM hist_posting WHERE payment_type IS NOT NULL")[0]["n"], 0)
        # первая загрузка заказов за год попадает в витрину целиком
        first = db.rows("SELECT MIN(date_msk) d FROM mart_daily_sku WHERE orders_all_qty>0")[0]["d"]
        self.assertEqual(first, db.rows("SELECT MIN(date_msk) d FROM hist_posting_item")[0]["d"])
        r = db.rows("""SELECT SUM(orders_qty) q, SUM(orders_sum) s, SUM(orders_ozon_bank_qty) b FROM mart_daily_sku""")[0]
        it = db.rows("""SELECT SUM(i.quantity) q, SUM(i.price*i.quantity) s, SUM(CASE WHEN h.is_ozon_bank=1 THEN i.quantity END) b
                        FROM hist_posting_item i JOIN hist_posting h USING (shop, posting_number)
                        WHERE i.status NOT LIKE 'cancelled%'""")[0]
        self.assertEqual(r["q"], it["q"])
        self.assertAlmostEqual(r["s"], it["s"], 1)
        self.assertEqual(r["b"], it["b"])
        d = config.now_msk().date().isoformat()
        s = mart.series("M1", "order_price_avg", "2000-01-01", d)
        self.assertTrue(820 <= s["summary"]["total"] <= 940)    # средняя цена, а не ×100
        s = mart.series("M1", "ozon_bank_share", "2000-01-01", d)
        self.assertTrue(0 < s["summary"]["total"] < 100)
        # сколько заплатил покупатель: в демо цена покупателя = 86 % цены продавца
        s = mart.series("M1", "customer_paid_share", "2000-01-01", d)
        self.assertAlmostEqual(s["summary"]["total"], 86, 0)
        s = mart.series("M1", "customer_order_price_avg", "2000-01-01", d)
        self.assertTrue(700 <= s["summary"]["total"] <= 810)
        s = mart.series("M1", "ozon_discount_orders_pct", "2000-01-01", d)
        self.assertAlmostEqual(s["summary"]["total"], 14, 0)
        s = mart.series("M1", "buyer_discount_orders_pct", "2000-01-01", d)
        self.assertTrue(14 < s["summary"]["total"] < 100)
        it = db.rows("SELECT price, customer_price, ozon_discount_pct FROM hist_posting_item LIMIT 1")[0]
        self.assertAlmostEqual(it["ozon_discount_pct"], 14, 1)
        h = db.rows("SELECT amount, customer_amount, ozon_discount_pct FROM hist_posting WHERE customer_amount>0 LIMIT 1")[0]
        self.assertAlmostEqual(h["ozon_discount_pct"], 14, 1)


class GroupsBulkTest(DataTest):
    def setUp(self):
        super().setUp()
        self.add_shops(1)

    def test_move_rename_auto(self):
        from ozondata import groups
        runner.run("M1", "products,orders", opener=MockOzon(), sleep=NOSLEEP)
        g = lambda: {r["sku"]: (r["group_key"], r["source"]) for r in groups.listing("M1")}  # noqa: E731
        auto = g()
        self.assertEqual(groups.set_many("M1", [9001, 9004], "Карты"), 2)
        self.assertEqual(g()[9001], ("Карты", "manual"))
        groups.rename("M1", "Карты", "Карты памяти")
        self.assertEqual({k for k, v in g().items() if v[0] == "Карты памяти"}, {9001, 9004})
        self.assertEqual(db.rows("SELECT DISTINCT group_key FROM mart_daily_sku WHERE sku=9001")[0]["group_key"],
                         "Карты памяти")
        groups.set_many("M1", [9001, 9004], "")
        self.assertEqual(g(), auto)
        sold = {r["sku"]: r["sold"] for r in groups.listing("M1", ["FBO"])}
        self.assertEqual(sold[9004], 0)
        self.assertEqual(sold[9001], 1)

    def test_upgrade_from_060_loads_year(self):
        # в 0.6.0 были только товары заказов — первый сбор после обновления должен взять год, а не 30 дней
        db.upsert("hist_posting_item", [{"shop": "M1", "scheme": "FBO", "posting_number": "x", "sku": 9001,
                                         "date_msk": config.now_msk().date().isoformat(), "status": "delivered"}])
        runner.run("M1", "orders", opener=MockOzon(), sleep=NOSLEEP)
        first = db.rows("SELECT MIN(date_msk) d FROM hist_posting")[0]["d"]
        self.assertLess(first, (config.now_msk().date().replace(day=1)).isoformat())

    def test_cursor_loop_guard(self):
        class Ctx:  # Озон всё время отдаёт одну и ту же страницу с has_next
            code = "M1"

            class seller:
                n = 0

                @classmethod
                def post(cls, path, body):
                    cls.n += 1
                    return {"postings": [{"posting_number": "1"}], "cursor": "c%d" % cls.n, "has_next": True}
        pages = list(orders._pages(Ctx, "/v3/posting/fbo/list", "a", "b"))
        self.assertEqual(len(pages), 1)

    def test_interrupted_first_load_repeats(self):
        # прерванная загрузка: в hist_posting что-то есть, но успешного сбора не было → снова год
        runner.run("M1", "orders", opener=MockOzon(), sleep=NOSLEEP)
        self.assertTrue(orders.first_load_done("M1", ["FBO"]))
        db.connect().execute("DELETE FROM run_methods")
        self.assertFalse(orders.first_load_done("M1", ["FBO"]))
        db.connect().execute("DELETE FROM mart_daily_sku")
        runner.run("M1", "orders", opener=MockOzon(), sleep=NOSLEEP)
        first = db.rows("SELECT MIN(date_msk) d FROM mart_daily_sku WHERE orders_all_qty>0")[0]["d"]
        self.assertEqual(first, db.rows("SELECT MIN(date_msk) d FROM hist_posting_item")[0]["d"])
        # после успешного сбора — только последние 30 дней
        self.assertTrue(orders.first_load_done("M1", ["FBO"]))

    def test_mart_backfill_after_interrupt(self):
        # заказы за год загружены и сбор отмечен успешным, но витрину до конца не пересчитали
        runner.run("M1", "orders", opener=MockOzon(), sleep=NOSLEEP)
        db.connect().execute("DELETE FROM mart_daily_sku")
        runner.run("M1", "orders", opener=MockOzon(), sleep=NOSLEEP)
        first = db.rows("SELECT MIN(date_msk) d FROM mart_daily_sku WHERE orders_all_qty>0")[0]["d"]
        self.assertEqual(first, db.rows("SELECT MIN(date_msk) d FROM hist_posting_item")[0]["d"])


class ReturnsTest(DataTest):
    """Возвраты вычитаются из заказов дня, когда заказ сделан; ДРР — от того, что осталось."""

    def test_returns_and_drr_net(self):
        from ozondata.collectors import returns
        self.add_shops(1, perf=True)
        shops.set_caps("M1", {"seller": True, "premium_pro": True, "analytics_full": True,
                              "ads": True, "ads_cpc": True, "ads_cpo": True})
        mock = MockOzon()
        r = runner.run("M1", "all", opener=mock, sleep=NOSLEEP)
        self.assertEqual(r["status"], "ok", r["summary"])
        self.assertEqual(mock.calls.count("/v1/returns/list") > 12, True)   # год кусками ≤ 45 дней
        n = db.rows("SELECT COUNT(*) n, COUNT(DISTINCT type) t FROM hist_return")[0]
        self.assertGreater(n["n"], 50)
        self.assertEqual(n["t"], 2)                                         # и отмены, и возвраты
        # возвращённое: только по неотменённым заказам, на дату заказа
        exp = db.rows("""SELECT SUM(i.price * i.quantity) s FROM hist_posting_item i
                         JOIN hist_return r ON r.shop=i.shop AND r.posting_number=i.posting_number AND r.sku=i.sku
                         WHERE i.status NOT LIKE 'cancelled%'""")[0]["s"]
        got = db.rows("SELECT SUM(orders_returned_sum) s, SUM(orders_sum) o, SUM(orders_net_sum) n FROM mart_daily_sku")[0]
        self.assertAlmostEqual(got["s"], exp, 0)
        self.assertAlmostEqual(got["n"], got["o"] - got["s"], 0)
        m = db.rows("""SELECT * FROM mart_daily_sku WHERE ads_expense>0 AND orders_returned_sum>0
                       AND orders_net_sum>0 LIMIT 1""")[0]
        self.assertAlmostEqual(m["drr_net"], m["ads_expense"] / m["orders_net_sum"] * 100, 1)
        s = mart.series("M1", "drr_net", m["date_msk"], m["date_msk"])
        it = next(i for i in s["items"] if i["sku"] == m["sku"])
        self.assertAlmostEqual(it["total"], m["drr_net"], 1)
        # следующий день: только последние 30 дней, витрина пересчитывается с дня самого раннего заказа
        mock.calls.clear()
        runner.run("M1", "orders", opener=mock, sleep=NOSLEEP)
        self.assertLessEqual(mock.calls.count("/v1/returns/list"), 2)   # 31 день: 30 + 1
        self.assertEqual(returns.parse("M1", [{"id": 0}]), [])


class MartUpgradeTest(DataTest):
    """Новая версия с новыми показателями витрины — при запуске витрина пересчитывается за всё собранное."""

    def test_rebuild_on_new_columns(self):
        import os
        from ozondata import server
        self.add_shops(1, perf=True)
        shops.set_caps("M1", {"seller": True, "ads": True, "ads_cpc": True, "ads_cpo": True})
        runner.run("M1", "all", opener=MockOzon(), sleep=NOSLEEP)
        n = lambda: db.rows("SELECT COUNT(*) n FROM mart_daily_sku WHERE drr_net IS NOT NULL")[0]["n"]
        full = n()
        self.assertGreater(full, 0)
        db.connect().execute("UPDATE mart_daily_sku SET drr_net=NULL, orders_net_sum=NULL")   # как до обновления
        server._rebuild_if_new_metrics()
        self.assertEqual(n(), full)
        self.assertTrue(os.path.exists(os.path.join(config.DATA_DIR, "mart_columns.txt")))
        db.connect().execute("UPDATE mart_daily_sku SET drr_net=NULL")
        server._rebuild_if_new_metrics()                    # подпись та же — второй раз не пересчитывает
        self.assertEqual(n(), 0)


class FboReportTest(DataTest):
    """Отчёт «Заказы со склада Ozon»: «Оплачено покупателем» → цена покупателя в заказах."""

    CSV = ('﻿"Номер заказа";"Номер отправления";"Принят в обработку";"Дата отгрузки";"Статус";"Объект размещения";'
           '"Дата доставки";"Фактическая дата передачи в доставку";"Сумма для расчета тарифа";"Название товара";"SKU";'
           '"Артикул";"Доупаковка";"Пломбирование";"Оплачено покупателем";"Код валюты покупателя";"Количество";'
           '"Кластер отгрузки";"Кластер доставки";"Склад отгрузки";"Способ доставки";"Сегмент клиента";'
           '"Юридическое лицо";"Способ оплаты"\n'
           '"1-1";"1-1-1";"2026-12-01 07:33:41";"2026-12-02 15:00:00";"Доставлен";"Склад";"2026-12-04 10:00:00";'
           '"2026-12-02 06:01:56";"4099.00";"Карта";"9001";"A1";"нет";"нет";"1795.46";"RUB";"1";"Ярославль";'
           '"Санкт-Петербург и СЗО";"ЯРОСЛАВЛЬ_РФЦ";"Курьер";"Не премиум";"нет";"Ozon Банк"\n'
           '"2-1";"2-1-1";"2026-12-01 08:00:00";"";"Ожидает сборки";"Склад";"";"";"1000.00";"Карта";"9001";"A1";'
           '"нет";"нет";"1600.00";"RUB";"2";"Москва";"Москва";"ХОРУГВИНО_РФЦ";"ПВЗ";"Премиум";"да";"СБП"\n')

    def test_parse_and_apply(self):
        from ozondata.collectors import fbo_report
        rows = {r["posting_number"]: r for r in fbo_report.parse_csv("M1", self.CSV.encode("utf-8"))}
        a, b = rows["1-1-1"], rows["2-1-1"]
        self.assertEqual((a["sku"], a["paid_total"], a["customer_price"], a["date_msk"], a["cluster_to"]),
                         (9001, 1795.46, 1795.46, "2026-12-01", "Санкт-Петербург и СЗО"))
        self.assertEqual(a["handed_to_delivery_at"], "2026-12-02 06:01:56")
        self.assertEqual((b["customer_price"], b["is_legal"]), (800.0, 1))       # за 1 шт
        db.upsert("hist_fbo_report", list(rows.values()))
        db.upsert("hist_posting_item", [{"shop": "M1", "scheme": "FBO", "posting_number": "1-1-1", "sku": 9001,
                                         "date_msk": "2026-12-01", "quantity": 1, "price": 2000, "old_price": 4099}])
        db.upsert("hist_posting", [{"shop": "M1", "posting_number": "1-1-1", "scheme": "FBO"}])
        self.assertEqual(fbo_report.apply_to_orders("M1"), "2026-12-01")
        i = db.rows("SELECT * FROM hist_posting_item")[0]
        self.assertEqual((i["customer_price"], i["ozon_discount_pct"]), (1795.46, 10.23))
        self.assertAlmostEqual(i["buyer_discount_pct"], 56.2, 1)
        h = db.rows("SELECT * FROM hist_posting")[0]
        self.assertEqual((h["customer_amount"], h["ozon_discount_pct"]), (1795.46, 10.23))
        self.assertIsNone(fbo_report.apply_to_orders("M1"))                     # повтор — ничего не меняет

    def test_collect_keeps_price_after_orders_refetch(self):
        self.add_shops(1)
        mock = MockOzon()
        r = runner.run("M1", "orders", opener=mock, sleep=NOSLEEP)
        self.assertEqual(r["status"], "ok", r["summary"])
        self.assertGreater(mock.calls.count("/v1/report/postings/create"), 11)   # год кусками ≤ 31 дня
        q = "SELECT COUNT(*) n FROM hist_posting_item WHERE customer_price > 0"
        n1 = db.rows(q)[0]["n"]
        self.assertGreater(n1, 100)
        runner.run("M1", "postings", opener=MockOzon(), sleep=NOSLEEP)          # API заказов перезаписал строки
        self.assertEqual(db.rows(q)[0]["n"], n1)                                # цена покупателя на месте
