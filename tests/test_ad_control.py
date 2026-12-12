import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ozondata import db, events
from ozondata.collectors import ads


class Controls(unittest.TestCase):
    def test_manual(self):
        for raw in ("-1", "inf", "NaN", "101"):
            with self.assertRaises(ValueError):
                events.validated_action(dict(type="installment_on", new_value=raw))
        self.assertEqual(events.validated_action(dict(type="installment_on", new_value="2,5"))["new_value"], "2.5")
        self.assertIsNone(ads.promo_flag(None))
        self.assertEqual(ads.promo_flag("false"), 0)

    def test_slots(self):
        conn = db.connect(":memory:")
        db.init(conn)
        self.addCleanup(conn.execute, "DELETE FROM snap_ad_control")
        perf = Mock()
        ctx = SimpleNamespace(shop={}, code="demo", slot="2026-12-12T09", date_msk="2026-12-12", perf=perf)
        listing = {"list": [{"id": 10, "state": "CAMPAIGN_STATE_RUNNING", "advObjectType": "SKU",
                            "dailyBudget": 500000000}]}
        with patch.object(db, "connect", return_value=conn):
            perf.get.side_effect = [listing, {"products": [{"sku": "12", "bid": "15000000"}]}]
            self.assertEqual(ads.run_control(ctx), 2)
            self.assertEqual(ads.run_control(ctx), 2)
            ctx.slot = "2026-12-12T12"
            perf.get.side_effect = [listing, ads.ApiError(500, "error", "test")]
            with self.assertRaises(ads.ApiError):
                ads.run_control(ctx)
            self.assertEqual(db.rows("SELECT bid FROM snap_ad_control WHERE sku=12"), [{"bid": 15}])
            perf.get.side_effect = [listing, {"products": [{"sku": "12", "bid": "17000000"}]}]
            self.assertEqual(ads.run_control(ctx), 2)
            self.assertEqual(len(db.rows("SELECT * FROM snap_ad_control")), 4)
