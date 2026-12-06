"""Остатки по кластерам, локальность, акции Озона, рейтинг продавца и контент-рейтинг."""
from tests.base import DataTest
from ozondata import config, db, mart, runner
from ozondata.collectors import rating
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731


class RatingStocksTest(DataTest):
    def setUp(self):
        super().setUp()
        self.add_shops(1)

    def test_collect_and_mart(self):
        rep = runner.run("M1", "products,stocks,actions,rating", opener=MockOzon(), sleep=NOSLEEP)
        self.assertEqual({r["status"] for r in rep["items"]}, {"ok"}, rep["summary"])
        today = config.now_msk().date().isoformat()
        # остатки: 4 SKU × 3 кластера
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM snap_stock_cluster")[0]["n"], 12)
        # локальность: первый сбор — 14 дней
        self.assertEqual(db.rows("SELECT COUNT(DISTINCT date_msk) n FROM hist_local_sale")[0]["n"], 14)
        # акции: участвуют 101 и 103 → SKU 9001 и 9003
        self.assertEqual({r["sku"] for r in db.rows("SELECT sku FROM snap_action_product")}, {9001, 9003})
        # рейтинг: история за 90 дней + текущее значение, индекс локализации
        self.assertGreaterEqual(db.rows("SELECT COUNT(DISTINCT date_msk) n FROM hist_seller_rating")[0]["n"], 90)
        loc = db.rows("SELECT value FROM hist_seller_rating WHERE rating='localization_index' AND date_msk=?", (today,))
        self.assertEqual(loc[0]["value"], 71)
        m = {r["sku"]: r for r in db.rows("SELECT * FROM mart_daily_sku WHERE date_msk=?", (today,))}
        self.assertEqual((m[9001]["ozon_actions"], m[9001]["action_price_min"]), (1, 799))
        self.assertEqual(m[9004]["ozon_actions"], 0)
        self.assertEqual(m[9001]["content_rating"], 87.5)
        self.assertEqual(m[9001]["shop_localization"], 71)
        self.assertEqual(m[9001]["stock_available"], db.rows(
            "SELECT SUM(available) s FROM snap_stock_cluster WHERE sku=9001")[0]["s"])

    def test_level_agg(self):
        runner.run("M1", "products,stocks", opener=MockOzon(), sleep=NOSLEEP)
        today = config.now_msk().date().isoformat()
        s = mart.series("M1", "stock_available", "2000-01-01", today)
        total_today = db.rows("SELECT SUM(available) s FROM snap_stock_cluster")[0]["s"]
        self.assertEqual(s["summary"]["values"][today], total_today)     # за день — сумма по товарам
        self.assertEqual(s["summary"]["total"], total_today)             # один день — среднее = он же

    def test_parse_summary_flags(self):
        rows = rating.parse_summary("M1", {"premium": True, "groups": []}, "2026-12-05")
        self.assertEqual([(r["rating"], r["value"]) for r in rows], [("premium", 1.0)])


class DaySummaryTest(DataTest):
    def test_yesterday_vs_week_ago(self):
        def row(d, sku, **kw):
            r = {"shop": "M1", "sku": sku, "date_msk": d}
            r.update(kw)
            return r
        db.upsert("mart_daily_sku", [
            row("2026-12-05", 1, ordered_units=3, revenue=3000, ads_expense=300, buyer_share_avg=0.8),
            row("2026-12-05", 2, ordered_units=1, revenue=1000, ads_expense=100, buyer_share_avg=0.9),
            row("2026-11-28", 1, ordered_units=2, revenue=2000, ads_expense=500),
        ])
        s = mart.day_summary("2026-12-05")
        self.assertEqual(s["prev_date"], "2026-11-28")
        cur, prev = s["cur"]["M1"], s["prev"]["M1"]
        self.assertEqual((cur["orders_qty"], cur["orders_sum"], cur["orders_src"]), (4, 4000, "analytics"))
        self.assertAlmostEqual(cur["drr"], 10.0)
        self.assertAlmostEqual(cur["buyer_share"], 0.825)  # среднее с весом заказов: (0.8·3 + 0.9·1) / 4
        self.assertAlmostEqual(prev["drr"], 25.0)
        self.assertIsNone(prev["buyer_share"])
