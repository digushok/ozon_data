"""1.15.1: снимок остатков пишется только целиком; SKU, которых нет в общем ответе, переспрашиваются."""
from tests.base import DataTest
from ozondata import db, runner
from ozondata.collectors import stocks
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731


class DropLast(MockOzon):
    """Озон «теряет» последний SKU, если в запросе их много (как неполный ответ)."""
    def _v1_analytics_stocks(self, b, q, r):
        skus = list(b.get("skus") or [])
        if len(skus) > 1:
            skus = skus[:-1]
        return super()._v1_analytics_stocks(dict(b, skus=skus), q, r)


class FailSecond(MockOzon):
    n = 0

    def _v1_analytics_stocks(self, b, q, r):
        FailSecond.n += 1
        if FailSecond.n == 2:
            raise RuntimeError("обрыв посередине")
        return super()._v1_analytics_stocks(b, q, r)


class StocksFullTest(DataTest):
    def setUp(self):
        super().setUp()
        self.add_shops(1)
        self.old = stocks.CHUNK

    def tearDown(self):
        stocks.CHUNK = self.old
        super().tearDown()

    def skus(self):
        return {r["sku"] for r in db.rows("SELECT DISTINCT sku FROM snap_stock_cluster")}

    def test_missing_sku_rechecked(self):
        runner.run("M1", "products", opener=MockOzon(), sleep=NOSLEEP)
        db.connect().execute("UPDATE dim_product SET stock_fbo = 5 WHERE shop = 'M1'")
        rep = runner.run("M1", "stocks", opener=DropLast(), sleep=NOSLEEP)
        self.assertEqual({r["status"] for r in rep["items"]}, {"ok"}, rep["summary"])
        self.assertEqual(self.skus(), {9001, 9002, 9003, 9004})

    def test_failed_request_keeps_full_snapshot(self):
        runner.run("M1", "products,stocks", opener=MockOzon(), sleep=NOSLEEP)
        before = self.skus()
        n0 = db.rows("SELECT COUNT(*) n FROM snap_stock_cluster")[0]["n"]
        stocks.CHUNK = 2
        FailSecond.n = 0
        rep = runner.run("M1", "stocks", opener=FailSecond(), sleep=NOSLEEP)
        self.assertIn("error", {r["status"] for r in rep["items"]})
        self.assertEqual(self.skus(), before)                           # прошлый полный снимок цел
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM snap_stock_cluster")[0]["n"], n0)

    def test_rerun_replaces_day(self):
        runner.run("M1", "products,stocks", opener=MockOzon(), sleep=NOSLEEP)
        db.connect().execute("INSERT INTO snap_stock_cluster (shop, date_msk, sku, cluster_id, warehouse_id, available) "
                             "SELECT shop, date_msk, 9999, 1, 1, 50 FROM snap_stock_cluster LIMIT 1")
        runner.run("M1", "stocks", opener=MockOzon(), sleep=NOSLEEP)
        self.assertNotIn(9999, self.skus())                             # строка устаревшего SKU за день убрана
