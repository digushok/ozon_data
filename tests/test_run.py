from datetime import datetime

from tests.base import DataTest
from ozondata import config, db, mart, probe, runner, scheduler, shops
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731


class RunTest(DataTest):
    def test_collect_idempotent_and_mart(self):
        codes = self.add_shops(2)
        for c in codes:
            shops.set_caps(c, {"seller": True, "premium_pro": True})
        r1 = runner.run("all", "all", opener=MockOzon(), sleep=NOSLEEP)
        self.assertEqual(r1["status"], "ok", r1["summary"])
        n1 = db.counts()
        r2 = runner.run("all", "all", opener=MockOzon(), sleep=NOSLEEP, slot=r1["slot"])
        self.assertEqual(r2["status"], "ok")
        n2 = db.counts()
        for t in ("dim_product", "dim_sku", "snap_price", "snap_price_details", "mart_daily_sku"):
            self.assertGreater(n1[t], 0, t)
            self.assertEqual(n1[t], n2[t], "повтор не должен плодить дубли: " + t)
        m = db.rows("SELECT * FROM mart_daily_sku WHERE shop='M1' AND sku=9001 AND snapshots>0")[0]
        self.assertIsNotNone(m["customer_price_avg"])
        self.assertAlmostEqual(m["buyer_share_avg"], m["customer_price_avg"] / m["seller_price_avg"], places=3)
        s = mart.series("M1", "buyer_share_avg", m["date_msk"], m["date_msk"])
        self.assertEqual(len(s["items"]), 4)

    def test_failed_method_does_not_stop_others(self):
        self.add_shops(1)
        shops.set_caps("M1", {"seller": True, "premium_pro": True})
        r = runner.run("M1", "all", opener=MockOzon(fail={"/v1/product/prices/details": 500}), sleep=NOSLEEP)
        st = {x["collector"]: x["status"] for x in r["items"]}
        self.assertEqual(st["price_details"], "error")
        self.assertEqual(st["prices"], "ok")
        self.assertEqual(r["status"], "partial")
        self.assertIn("✗", r["summary"])

    def test_premium_skipped_without_caps(self):
        self.add_shops(1)
        shops.set_caps("M1", {"seller": True, "premium_pro": False})
        r = runner.run("M1", "all", opener=MockOzon(), sleep=NOSLEEP)
        st = {x["collector"]: x["status"] for x in r["items"]}
        self.assertEqual(st["price_details"], "skipped")


class ProbeTest(DataTest):
    def test_caps(self):
        self.add_shops(1, perf=True)
        res = probe.run(shops.get("M1"), opener=MockOzon(premium_pro=True, reviews=False, ads=True))
        caps = res["caps"]
        self.assertTrue(caps["seller"])
        self.assertTrue(caps["premium_pro"])
        self.assertFalse(caps["reviews"])
        self.assertTrue(caps["ads"])
        # запросы проверки проходят валидацию Озона (её повторяет MockOzon)
        bad = [(r["method"], r["message"]) for r in res["results"] if r["status"] == "error"]
        self.assertEqual(bad, [])

    def test_no_premium(self):
        self.add_shops(1)
        caps = probe.run(shops.get("M1"), opener=MockOzon(premium_pro=False, ads=False))["caps"]
        self.assertTrue(caps["seller"])
        self.assertFalse(caps["premium_pro"])
        self.assertFalse(caps["ads"])


class SchedulerTest(DataTest):
    def test_missed_slots_not_caught_up(self):
        self.add_shops(1)
        calls = []

        def fake_run(code, what, trigger, slot, schedule):
            calls.append((schedule, slot))
            return {"status": "ok", "run_id": len(calls)}

        t = lambda h, m=0, d=4: datetime(2026, 12, d, h, m, tzinfo=config.MSK)  # noqa: E731
        scheduler.tick(t(1), run=fake_run)                       # слот 00:00, до ежедневного
        self.assertEqual(calls, [("prices", "2026-12-04T00:00")])
        acts = scheduler.tick(t(10, 5), run=fake_run)            # проспали 03:00 и 06:00
        missed = [a[3] for a in acts if a[0] == "missed"]
        self.assertEqual(missed, ["2026-12-04T03:00", "2026-12-04T06:00"])
        self.assertIn(("prices", "2026-12-04T09:00"), calls)
        self.assertIn(("daily", "2026-12-04T09:00"), calls)      # ежедневный — в тот же день, хоть и поздно
        n = len(calls)
        scheduler.tick(t(10, 40), run=fake_run)                  # повторно ничего не запускается
        self.assertEqual(len(calls), n)
        st = {r["slot"]: r["status"] for r in db.rows("SELECT * FROM snapshot_slots WHERE kind='prices'")}
        self.assertEqual(st["2026-12-04T03:00"], "missed")
        self.assertEqual(st["2026-12-04T09:00"], "ok")


class LiveMartTest(DataTest):
    """Пока идёт сбор, витрина пересчитывается по ходу — за уже загруженное; в конце — полностью."""

    def test_live_rebuild(self):
        import threading
        from ozondata import mart
        self.add_shops(1)
        calls, orig, old_every = [], mart.rebuild, runner.LIVE_EVERY
        rebuilt = threading.Event()

        def rec(code, date_from=None, date_to=None):
            calls.append(date_from)
            res = orig(code, date_from, date_to)
            rebuilt.set()
            return res
        mock = MockOzon()

        def opener(req, timeout):
            # сбор «долгий»: аналитика ждёт, пока витрину пересчитают по ходу (не зависит от скорости машины)
            if req.full_url.endswith("/v1/analytics/data"):
                self.assertTrue(rebuilt.wait(10), "витрина не пересчиталась по ходу сбора")
            return mock(req, timeout)
        mart.rebuild = rec
        runner.LIVE_EVERY = 0.05
        try:
            r = runner.run("M1", "products,orders,analytics", opener=opener, sleep=lambda s: None)
        finally:
            mart.rebuild, runner.LIVE_EVERY = orig, old_every
        self.assertEqual(r["status"], "ok", r["summary"])
        self.assertGreater(len(calls), 1)                          # были пересчёты по ходу сбора и в конце
        self.assertTrue(calls[0] and calls[0] < "2026-06-01")      # по ходу — за весь догружаемый год
        self.assertGreater(db.rows("SELECT COUNT(*) n FROM mart_daily_sku")[0]["n"], 0)


class ShopLockTest(DataTest):
    def test_other_shop_runs_while_first_collects(self):
        """Пока собирается один магазин, другой можно запустить; тот же магазин — нет."""
        import threading
        from ozondata import server
        self.add_shops(2)
        started, release = threading.Event(), threading.Event()
        mock = MockOzon()

        def slow(req, timeout=None):
            if threading.current_thread().name == "slow-M1" and not release.is_set():
                started.set()
                release.wait(20)
            return mock(req, timeout)
        t = threading.Thread(target=lambda: runner.run("M1", "products", opener=slow, sleep=lambda s: None),
                             name="slow-M1")
        t.start()
        self.assertTrue(started.wait(20))
        self.assertEqual(runner.busy_shops(), ["M1"])
        self.assertIn("error", server.api_collect({"shop": "M1", "what": "products"}))
        self.assertIn("error", server.api_collect({"shop": "all", "what": "products"}))
        r = runner.run("M2", "products", opener=mock, sleep=lambda s: None)    # не ждёт M1
        self.assertEqual(r["status"], "ok", r["summary"])
        self.assertEqual(runner.current()["active"].get("M1") is not None, True)  # состояние M1 не сброшено
        release.set()
        t.join(30)
        self.assertEqual(runner.busy_shops(), [])
        self.assertIsNone(runner.current()["run_id"])
