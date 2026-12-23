"""2.3.0: свежие заказы, остатки и цены по просьбе «Поставок» — короткий сбор, повтор не чаще раза в 10 минут."""
import time
from datetime import timedelta

from tests.base import DataTest
from ozondata import config, db, fresh, runner, shops
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731


class Spy(MockOzon):
    since = []

    def _v3_posting_fbo_list(self, b, q, r):
        Spy.since.append((b.get("filter") or {}).get("since"))
        return super()._v3_posting_fbo_list(b, q, r)


class FreshTest(DataTest):
    def setUp(self):
        super().setUp()
        self.add_shops(1)
        self.cid = shops.all_shops()[0]["client_id"]
        self.real = runner.run
        fresh._jobs.clear()
        Spy.since = []
        runner.run = lambda *a, **k: self.real(*a, **dict(k, opener=Spy(), sleep=NOSLEEP))

    def tearDown(self):
        runner.run = self.real
        super().tearDown()

    def first(self):
        runner.run("M1", "products,orders,stocks,prices")
        Spy.since = []

    def test_not_before_first_load(self):
        with self.assertRaises(ValueError):
            fresh.start({"client_id": self.cid})

    def test_unknown_shop(self):
        with self.assertRaises(ValueError):
            fresh.start({"client_id": "нет такого"})

    def test_short_period_and_ready(self):
        self.first()
        st = fresh.start({"client_id": self.cid, "max_age": 0}, wait=True)
        self.assertTrue(st["ready"])
        self.assertEqual(st["errors"], [])
        self.assertEqual({r["collector"] for r in db.rows("SELECT collector FROM run_methods WHERE run_id="
                          "(SELECT MAX(run_id) FROM runs WHERE trigger='fresh')")}, set(fresh.NAMES))
        want = (config.now_utc() - timedelta(hours=37)).strftime("%Y-%m-%dT%H")
        self.assertGreaterEqual(Spy.since[0][:13], want)            # полтора дня, а не 30

    def test_recent_not_collected_again(self):
        self.first()
        n = db.rows("SELECT COUNT(*) n FROM runs")[0]["n"]
        st = fresh.start({"client_id": self.cid, "max_age": 10})
        self.assertTrue(st["ready"])
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM runs")[0]["n"], n)

    def test_only_asked_skus_one_request(self):
        """«Цены» называют товары партии: один запрос остатков, остальные строки снимка не трогаются."""
        self.first()
        rows = lambda: {(r["sku"], r["snapshot_at"]) for r in db.rows("SELECT sku, snapshot_at FROM snap_stock_cluster")}
        before = rows()
        skus = sorted({k for k, _t in before})[:2]
        db.connect().execute("UPDATE snap_stock_cluster SET snapshot_at='2026-01-01T00:00:00Z'")
        asked = []
        real = Spy._v1_analytics_stocks

        def spy(mock, b, q, r):
            asked.append(b["skus"])
            return real(mock, b, q, r)

        Spy._v1_analytics_stocks = spy
        try:
            st = fresh.start({"shop": "M1", "max_age": 10, "skus": skus}, wait=True)
        finally:
            Spy._v1_analytics_stocks = real
        self.assertEqual(st["errors"], [])
        self.assertEqual(asked, [[str(x) for x in skus]])
        after = rows()
        self.assertEqual({k for k, _t in after}, {k for k, _t in before})
        self.assertEqual({k for k, t in after if t != "2026-01-01T00:00:00Z"}, set(skus))

    def test_period_reaches_last_collect(self):
        """Программа стояла 5 дней — догружаются все 5, дыры в заказах нет."""
        self.first()
        old = config.now_utc() - timedelta(days=5)
        db.connect().execute("UPDATE run_methods SET started_at=? WHERE collector='postings'", (config.iso(old),))
        now = config.now_utc()
        got = fresh.since_of("M1", now - timedelta(days=31), now)
        self.assertAlmostEqual((old - got).total_seconds(), 7200, delta=5)
        self.assertEqual(fresh.since_of("M1", now - timedelta(days=3), now), now - timedelta(days=3))

    def test_background_ready_before_mart(self):
        self.first()
        fresh.start({"shop": "M1", "max_age": 0})
        for _ in range(200):
            st = fresh.status({"shop": "M1"})
            if st["ready"] and not st["running"]:
                break
            time.sleep(.05)
        self.assertTrue(st["ready"])
        self.assertLess(st["age_min"], 1)
