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

    def test_fbs_and_rfbs(self):
        config.save_settings({"schemes": ["FBS", "rFBS"]})
        runner.run("M1", "products,prices,analytics,orders", opener=MockOzon(), sleep=NOSLEEP)
        by = {(r["scheme"], r["sku"]) for r in db.rows("SELECT DISTINCT scheme, sku FROM hist_posting_item")}
        self.assertEqual(by, {("FBS", 9004), ("rFBS", 9003)})
        skus, _ = self._skus()
        self.assertEqual(skus, {9003, 9004})
        config.save_settings({"schemes": ["rFBS"]})
        skus, _ = self._skus()
        self.assertEqual(skus, {9003})

    def test_settings_validation(self):
        self.assertEqual(config.save_settings({"schemes": ["XYZ"]})["schemes"], ["FBO"])
        self.assertEqual(orders.fbs_scheme({"tpl_integration_type": "3pl_tracking"}), "rFBS")
        self.assertEqual(orders.fbs_scheme({"tpl_integration_type": "ozon"}), "FBS")
