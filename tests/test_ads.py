from tests.base import DataTest
from datetime import timedelta

from ozondata import config, db, mart, perfreport, runner, shops
from ozondata.collectors import ads
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731


class ReportParseTest(DataTest):
    def test_numbers_and_dates(self):
        self.assertEqual(perfreport.ru_num("1 234,56"), 1234.56)
        self.assertEqual(perfreport.ru_num("1\xa0234"), 1234.0)
        self.assertEqual(perfreport.ru_num("12,5%"), 12.5)
        self.assertIsNone(perfreport.ru_num("—"))
        self.assertEqual(perfreport.ru_date("01.12.2026"), "2026-12-01")
        self.assertEqual(perfreport.ru_date("2026-11-30T21:30:00Z"), "2026-12-01")  # по Москве

    def test_json_report_by_campaign(self):
        data = ('{"123456": {"title": "К", "report": {"rows": [{"date": "02.12.2026", "sku": "9001", '
                '"views": "1 000", "clicks": "20", "moneySpent": "250,50", "orders": "2", "ordersMoney": "1 800,00", '
                '"newField": "x"}], "totals": {"views": "1 000"}}}}').encode()
        rows = ads.parse_sku_rows("M1", perfreport.decode(data), "report")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["campaign_id"], r["sku"], r["date_msk"]), ("123456", 9001, "2026-12-02"))
        self.assertEqual((r["views"], r["expense"], r["sales"]), (1000.0, 250.5, 1800.0))
        self.assertIn("newField", r["extra_json"])

    def test_csv_with_title_and_totals(self):
        text = ("Отчёт;;\nДата;Номер заказа;SKU;Стоимость, ₽;Ставка, %;Ставка, ₽;Расход, ₽\n"
                "03.12.2026;0001-1;9002;900,00;8,5;76,50;76,50\nВсего;;;;;;76,50\n")
        rows = ads.parse_cpo("M1", perfreport.decode(("﻿" + text).encode()), "all_sku")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["order_key"], r["sku"], r["price"], r["bid_percent"], r["bid_rub"], r["expense"]),
                         ("0001-1", 9002, 900.0, 8.5, 76.5, 76.5))

    # строка JSON-отчёта «все товары» в том виде, как её отдал Озон (16.12.2026)
    ALL_SKU_JSON = ('{"rows": [{"date": "11.12.2026", "orderId": "41890937458", "orderNumber": "0266683391-0035", '
                    '"sku": "6125037525", "advSku": "6125037525", "vendor_code": "9микро64", "title": "Карта", '
                    '"quantity": "2", "price": "1216", "sale_price": "2432", "bid": "6", "abs_bid": "72,96", '
                    '"adv_money_spent": "145,92"}]}')

    def test_all_sku_json(self):
        rows = ads.parse_cpo("M1", perfreport.decode(self.ALL_SKU_JSON.encode()), "all_sku")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["date_msk"], r["sku"], r["offer_id"], r["quantity"], r["sale_price"]),
                         ("2026-12-11", 6125037525, "9микро64", 2.0, 2432.0))
        self.assertEqual((r["bid_percent"], r["bid_rub"], r["expense"]), (6.0, 72.96, 145.92))
        self.assertNotIn("adv_money_spent", r["extra_json"] or "")

    def test_fix_old_rows_and_mart(self):
        """Строки, собранные до 1.23.1 (расход в extra_json), исправляются и попадают в витрину."""
        self.add_shops(1)
        db.upsert("hist_ad_cpo_order", [{
            "shop": "M1", "report": "all_sku", "order_key": "41890937458", "date_msk": "2026-12-11",
            "order_id": "41890937458", "sku": 6125037525, "adv_sku": 6125037525, "quantity": 2, "price": 1216,
            "sale_price": 2432, "bid_rub": 6, "expense": None,
            "extra_json": '{"vendor_code": "9микро64", "abs_bid": "72,96", "adv_money_spent": "145,92"}'}])
        self.assertEqual(ads.fix_cpo_rows(), 1)
        r = db.rows("SELECT * FROM hist_ad_cpo_order")[0]
        self.assertEqual((r["expense"], r["bid_rub"], r["bid_percent"], r["offer_id"]),
                         (145.92, 72.96, 6.0, "9микро64"))
        self.assertEqual(ads.fix_cpo_rows(), 0)          # второй раз — нечего
        mart.rebuild("M1", "2026-12-11", "2026-12-11")
        m = db.rows("SELECT * FROM mart_daily_sku WHERE shop='M1' AND sku=6125037525")[0]
        self.assertAlmostEqual(m["ads_expense_cpo"], 145.92)
        self.assertAlmostEqual(m["ads_expense"], 145.92)
        self.assertAlmostEqual(m["ads_sales"], 2432.0)

    def test_zip_report(self):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("777.csv", "Дата;SKU;Показы;Расход, ₽\n01.12.2026;9001;10;5,5\n")
            z.writestr("778.csv", "Дата;SKU;Показы;Расход, ₽\n01.12.2026;9001;20;7\n")
        rows = ads.parse_sku_rows("M1", perfreport.decode(buf.getvalue()), "report")
        self.assertEqual(sorted((r["campaign_id"], r["expense"]) for r in rows), [("777", 5.5), ("778", 7.0)])


class AdsRunTest(DataTest):
    def test_collect_and_drr(self):
        self.add_shops(1, perf=True)
        shops.set_caps("M1", {"seller": True, "premium_pro": True, "analytics_full": True,
                              "ads": True, "ads_cpc": True, "ads_cpo": True})
        r = runner.run("M1", "all", opener=MockOzon(), sleep=NOSLEEP)
        self.assertEqual(r["status"], "ok", r["summary"])
        n1 = db.counts()
        for t in ("hist_analytics_sku_day", "ad_campaigns", "hist_ad_campaign_day", "hist_ad_sku_day",
                  "hist_ad_cpo_order"):
            self.assertGreater(n1[t], 0, t)
        camp = db.rows("SELECT * FROM hist_ad_campaign_day WHERE campaign_id='1101' LIMIT 1")[0]
        self.assertEqual(camp["expense_bonus"], 50.0)          # склеились daily и expense
        self.assertIsNotNone(camp["views"])
        m = db.rows("""SELECT * FROM mart_daily_sku WHERE shop='M1' AND ads_expense>0 AND revenue>0
                       AND ads_sales>0 LIMIT 1""")[0]
        self.assertAlmostEqual(m["ads_expense"], m["ads_expense_cpc"] + m["ads_expense_cpo"], places=2)
        self.assertAlmostEqual(m["drr_total"], m["ads_expense"] / m["revenue"] * 100, places=1)
        self.assertAlmostEqual(m["drr_ads"], m["ads_expense"] / m["ads_sales"] * 100, places=1)
        # итог ДРР за период — сумма расходов / сумма выручки, а не среднее процентов
        s = mart.series("M1", "drr_total", m["date_msk"], m["date_msk"])
        it = next(i for i in s["items"] if i["sku"] == m["sku"])
        self.assertAlmostEqual(it["total"], m["drr_total"], places=1)
        rows = db.rows("SELECT SUM(ads_expense) e, SUM(revenue) r FROM mart_daily_sku WHERE date_msk=?",
                       (m["date_msk"],))[0]
        self.assertAlmostEqual(s["summary"]["total"], rows["e"] / rows["r"] * 100, places=1)
        # группа одной линией: сумма расходов / сумма выручки по товарам группы
        s = mart.series("M1", "drr_total", m["date_msk"], m["date_msk"])
        g = next(x for x in s["groups"] if x["group"] == m["group_key"])
        rows = db.rows("""SELECT SUM(ads_expense) e, SUM(revenue) r, COUNT(*) n FROM mart_daily_sku
                          WHERE shop='M1' AND date_msk=? AND group_key=?""", (m["date_msk"], m["group_key"]))[0]
        self.assertEqual(g["count"], rows["n"])
        self.assertAlmostEqual(g["values"][m["date_msk"]], rows["e"] / rows["r"] * 100, places=1)
        self.assertEqual(g["key"], "g:M1:" + m["group_key"])
        s = mart.series("M1", "ads_expense", m["date_msk"], m["date_msk"])
        g = next(x for x in s["groups"] if x["group"] == m["group_key"])
        self.assertAlmostEqual(g["total"], rows["e"], places=1)
        # повтор — без дублей
        runner.run("M1", "ads,analytics", opener=MockOzon(), sleep=NOSLEEP)
        n2 = db.counts()
        for t in ("hist_analytics_sku_day", "hist_ad_campaign_day", "hist_ad_sku_day", "hist_ad_cpo_order",
                  "mart_daily_sku"):
            self.assertEqual(n1[t], n2[t], t)

    def test_no_ads_keys_skipped(self):
        self.add_shops(1)
        r = runner.run("M1", "ads", opener=MockOzon(), sleep=NOSLEEP)
        self.assertTrue(all(x["status"] == "skipped" for x in r["items"]))
        self.assertEqual(r["status"], "ok")


class AdsDeepLoadTest(DataTest):
    """Первый сбор рекламы — год назад, от свежих дат к старым; где Озон перестал отдавать — там и стоп."""

    def test_deep_load_once(self):
        from ozondata.collectors import ads
        self.add_shops(1, perf=True)
        shops.set_caps("M1", {"seller": True, "ads": True, "ads_cpc": True, "ads_cpo": True})
        mock = MockOzon()
        mock.ads_max_age_days = 150
        r = runner.run("M1", "ads", opener=mock, sleep=NOSLEEP)
        self.assertEqual(r["status"], "ok", r["summary"])
        first = db.rows("SELECT MIN(date_msk) d FROM hist_ad_campaign_day")[0]["d"]
        today = config.now_msk().date()
        self.assertLess(first, (today - timedelta(days=60)).isoformat())          # больше обычных 14 дней
        self.assertGreaterEqual(first, (today - timedelta(days=150 + 62)).isoformat())
        for name in ("ads_campaigns", "ads_cpc_sku", "ads_cpo"):
            self.assertTrue(ads.deep_done("M1", name), name)
        self.assertGreater(db.rows("SELECT COUNT(DISTINCT date_msk) n FROM hist_ad_sku_day")[0]["n"], 60)
        # второй сбор — только обычный период: одно окно
        mock.calls.clear()
        runner.run("M1", "ads", opener=mock, sleep=NOSLEEP)
        # одно окно ежедневного сбора + быстрый расход за вчера и сегодня (ads_today, для уведомлений)
        self.assertEqual(mock.calls.count("/api/client/statistics/daily/json"), 2)


class AnalyticsDeepLoadTest(DataTest):
    """«Заказано на сумму» для «ДРР общего»: первый раз — год (без подписки — 3 месяца), дальше — обычный период."""

    def _first(self):
        return db.rows("SELECT MIN(date_msk) d FROM hist_analytics_sku_day")[0]["d"]

    def test_year_with_premium_then_normal(self):
        self.add_shops(1)
        shops.set_caps("M1", {"seller": True, "premium_pro": True, "analytics_full": True})
        today = config.now_msk().date()
        runner.run("M1", "analytics", opener=MockOzon(premium_pro=True), sleep=NOSLEEP)
        self.assertEqual(self._first(), (today - timedelta(days=364)).isoformat())
        self.assertTrue(ads.deep_done("M1", "analytics"))
        mock = MockOzon(premium_pro=True)
        runner.run("M1", "analytics", opener=mock, sleep=NOSLEEP)
        self.assertEqual(mock.calls.count("/v1/analytics/data"), 1)

    def test_basic_three_months(self):
        self.add_shops(1)
        shops.set_caps("M1", {"seller": True})
        runner.run("M1", "analytics", opener=MockOzon(), sleep=NOSLEEP)
        self.assertEqual(self._first(), (config.now_msk().date() - timedelta(days=89)).isoformat())
