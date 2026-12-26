"""Плитки «Аналитики»: темы, итог как в «Итого», сравнение с прошлым периодом."""
from datetime import timedelta

from tests.base import DataTest
from ozondata import config, db, mart


class ThemesTest(DataTest):
    def test_every_metric_in_one_theme(self):
        ids = [m for _, ms in mart.THEMES for m, _, _ in ms]
        self.assertEqual(sorted(ids), sorted(mart.METRIC_BY_ID))


class OverviewTest(DataTest):
    def setUp(self):
        super().setUp()
        now = config.now_msk()
        self.day = lambda back: (now - timedelta(days=back)).strftime("%Y-%m-%d")
        rows = []
        for back in range(0, 5):                      # сегодня, два дня периода и два дня до него
            for sku in (1, 2):
                rows.append({"shop": "M1", "sku": sku, "date_msk": self.day(back), "group_key": "A" if sku == 1 else "B",
                             "revenue": 1000 * sku if back < 3 else 500 * sku, "ads_expense": 100 * sku + back,
                             "stock_available": 10 * sku + back, "price_eod": 300 + sku * 7 + back})
        db.upsert("mart_daily_sku", rows)

    def test_totals_match_series(self):
        ids = list(mart.METRIC_BY_ID)
        for frm, to in ((2, 0), (2, 1), (0, 0)):
            got = mart.overview("M1", ids, self.day(frm), self.day(to))["metrics"]
            for m in ids:
                s = mart.series("M1", m, self.day(frm), self.day(to))["summary"]
                self.assertEqual(got[m]["total"], s["total"], m)
                self.assertEqual(got[m]["values"], s["values"], m)

    def test_compare_full_days_only(self):
        r = mart.overview("M1", ["revenue", "drr_total"], self.day(2), self.day(0))
        self.assertEqual((r["days"], r["prev_from"], r["prev_to"]), (2, self.day(4), self.day(3)))
        self.assertEqual(r["metrics"]["revenue"]["total"], 9000)       # вместе с сегодня
        self.assertEqual(r["metrics"]["revenue"]["cmp"], 6000)         # без сегодня
        self.assertEqual(r["metrics"]["revenue"]["prev"], 3000)

    def test_no_compare_without_history(self):
        m = mart.overview("M1", ["revenue"], self.day(4), self.day(1))["metrics"]["revenue"]
        self.assertIsNone(m["prev"])
        self.assertIsNone(mart.overview("M1", ["revenue"], self.day(0), self.day(0))["metrics"]["revenue"]["prev"])

    def test_selected_keys(self):
        def rev(*keys):
            return mart.overview(None, ["revenue"], self.day(1), self.day(1), list(keys))["metrics"]["revenue"]["total"]
        self.assertEqual(rev("M1:2"), 2000)
        self.assertEqual(rev("g:M1:A"), 1000)
        self.assertEqual(rev("g:M1:A", "M1:1", "M1:2"), 3000)          # товар и его группа не считаются дважды
        self.assertIsNone(rev("M2:1"))
