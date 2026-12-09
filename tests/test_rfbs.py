"""rFBS не учитывается: товары «только rFBS» не собираются, уже собранное по rFBS убирается при сборе."""
from tests.base import DataTest
from ozondata import config, db, rfbs, runner, shops
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731
WHAT = "products,prices,analytics,stocks,rating,actions,orders"


class RfbsTest(DataTest):
    def setUp(self):
        super().setUp()
        self.add_shops(1)
        shops.set_caps("M1", {"seller": True, "premium_pro": True, "analytics_full": True})

    def count(self, table, sku=9004):
        return db.rows("SELECT COUNT(*) n FROM %s WHERE sku=?" % table, (sku,))[0]["n"]

    def test_rfbs_only_not_collected(self):
        oz = MockOzon()
        oz.rfbs_products = {104}            # повербанк — остаток только на своём складе rFBS, по FBO не продавался
        rep = runner.run("M1", WHAT, opener=oz, sleep=NOSLEEP)
        self.assertNotIn("error", {r["status"] for r in rep["items"]}, rep["summary"])
        p = db.rows("SELECT rfbs_only, stock_rfbs, stock_fbo FROM dim_product WHERE product_id=104")[0]
        self.assertEqual((p["rfbs_only"], p["stock_rfbs"], p["stock_fbo"]), (1, 5, 0))
        self.assertEqual(rfbs.skus("M1"), {9004})
        for t in ("snap_price", "snap_price_details", "hist_analytics_sku_day", "snap_stock_cluster",
                  "snap_content_rating", "mart_daily_sku", "sku_groups"):
            self.assertEqual(self.count(t), 0, t)
        self.assertGreater(self.count("snap_price", 9001), 0)
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM dim_product WHERE rfbs_only=0")[0]["n"], 3)

    def test_already_collected_is_removed(self):
        # старая версия собрала всё: повербанк в ценах, витрине, группах, и заказы rFBS по флешке
        runner.run("M1", "products,prices,analytics", opener=MockOzon(), sleep=NOSLEEP)
        self.assertGreater(self.count("mart_daily_sku"), 0)
        d = config.now_msk().date().isoformat()
        db.upsert("hist_posting", [{"shop": "M1", "posting_number": "r-1", "scheme": "rFBS", "date_msk": d}])
        db.upsert("hist_posting_item", [{"shop": "M1", "posting_number": "r-1", "sku": 9003, "scheme": "rFBS",
                                         "date_msk": d, "quantity": 1},
                                        {"shop": "M1", "posting_number": "r-2", "sku": 9004, "scheme": "rFBS",
                                         "date_msk": d, "quantity": 1}])
        db.upsert("hist_return", [{"shop": "M1", "return_id": 1, "schema": "RFBS", "sku": 9003}])
        # теперь Озон показывает остаток повербанка только на складе rFBS — следующий сбор всё убирает
        oz = MockOzon()
        oz.rfbs_products = {104}
        runner.run("M1", "products,prices", opener=oz, sleep=NOSLEEP)
        self.assertEqual(rfbs.skus("M1"), {9004})
        for t in ("snap_price", "hist_analytics_sku_day", "mart_daily_sku", "sku_groups", "hist_posting_item"):
            self.assertEqual(self.count(t), 0, t)
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM hist_posting_item WHERE scheme='rFBS'")[0]["n"], 0)
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM hist_posting WHERE scheme='rFBS'")[0]["n"], 0)
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM hist_return")[0]["n"], 0)
        self.assertGreater(self.count("mart_daily_sku", 9003), 0)     # флешка продаётся и по FBO — осталась

    def test_fbo_stock_clears_flag(self):
        oz = MockOzon()
        oz.rfbs_products = {104}
        runner.run("M1", "products", opener=oz, sleep=NOSLEEP)
        self.assertEqual(rfbs.skus("M1"), {9004})
        oz.rfbs_products = set()            # товар привезли на склад Озона
        runner.run("M1", "products", opener=oz, sleep=NOSLEEP)
        self.assertEqual(rfbs.skus("M1"), set())

    def test_old_settings_with_rfbs(self):
        config.write_json(config.SETTINGS_PATH, {"schemes": ["FBO", "rFBS"]})
        self.assertEqual(config.settings()["schemes"], ["FBO"])
