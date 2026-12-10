"""Индекс цены Озона (цвет) числом в витрине — для графика в «Аналитике»."""
from ozondata import db, mart, runner
from ozondata.mock import MockOzon
from tests.base import DataTest

NOSLEEP = lambda s: None


class PriceColorTest(DataTest):
    def test_score(self):
        self.add_shops(1)
        runner.run("M1", "products,prices", opener=MockOzon(), sleep=NOSLEEP)
        rows = db.rows("SELECT color_index_eod c, color_index_score_eod s FROM mart_daily_sku WHERE c IS NOT NULL")
        self.assertTrue(rows)
        for r in rows:
            self.assertEqual(r["s"], mart.COLOR_SCORE.get(r["c"]))
        self.assertEqual(mart.COLOR_SCORE, {"SUPER": 4, "GREEN": 3, "YELLOW": 2, "RED": 1})
        self.assertIn("color_index_score_eod", mart.METRIC_BY_ID)
