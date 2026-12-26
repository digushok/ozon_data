"""Сегодняшний (неполный) день в «Аналитике»: отмечен и не входит в итог за период."""
from datetime import timedelta

from tests.base import DataTest
from ozondata import config, db, mart


class PartialDayTest(DataTest):
    def setUp(self):
        super().setUp()
        now = config.now_msk()
        self.today = now.strftime("%Y-%m-%d")
        self.yday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        # вчера: 1000 ₽ рекламы на 10000 ₽ заказов (10 %); сегодня с утра: 300 ₽ на 1000 ₽ (30 %)
        db.upsert("mart_daily_sku", [
            {"shop": "M1", "sku": 1, "date_msk": self.yday, "ads_expense": 1000, "orders_net_sum": 10000, "drr_net": 10.0},
            {"shop": "M1", "sku": 1, "date_msk": self.today, "ads_expense": 300, "orders_net_sum": 1000, "drr_net": 30.0},
        ])
        db.upsert("hist_posting_item", [{"shop": "M1", "posting_number": "P-1", "sku": 1, "date_msk": self.today,
                                         "quantity": 1, "price": 1000, "scheme": "FBO",
                                         "collected_at": "%sT03:30:00Z" % self.today}])

    def test_today_marked_and_not_in_total(self):
        s = mart.series("M1", "drr_net", self.yday, self.today)
        self.assertEqual(s["partial"]["date"], self.today)
        self.assertEqual(s["partial"]["until"], "06:30")            # 03:30 UTC = 06:30 по Москве
        self.assertTrue(s["partial_excluded"])
        self.assertEqual(s["summary"]["total"], 10.0)               # итог — только по полному дню
        self.assertEqual(s["items"][0]["total"], 10.0)
        self.assertEqual(s["summary"]["values"][self.today], 30.0)  # значение за сегодня есть, но с отметкой

    def test_only_today_total_kept(self):
        s = mart.series("M1", "drr_net", self.today, self.today)
        self.assertFalse(s["partial_excluded"])
        self.assertEqual(s["summary"]["total"], 30.0)

    def test_sum_keeps_today(self):
        s = mart.series("M1", "ads_expense", self.yday, self.today)
        self.assertEqual(s["partial"]["date"], self.today)
        self.assertFalse(s["partial_excluded"])
        self.assertEqual(s["summary"]["total"], 1300)

    def test_past_period_no_mark(self):
        s = mart.series("M1", "drr_net", self.yday, self.yday)
        self.assertIsNone(s["partial"])
