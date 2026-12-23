"""2.3.0: свежие заказы, остатки и цены по просьбе «Поставок» — короткий сбор, повтор не чаще раза в 10 минут."""
import time
from datetime import timedelta

from tests.base import DataTest
from ozondata import config, db, fresh, rfbs, runner, shops
from ozondata.collectors import stocks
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
        fresh._reports.clear()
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
        stocks._asked.clear()               # прошло время с прошлого запроса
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

    def runs(self):
        return [r["what"] for r in db.rows("SELECT what FROM runs WHERE trigger='fresh' ORDER BY run_id")]

    def old(self, *names):
        for n in names:
            db.connect().execute("UPDATE run_methods SET started_at='2026-01-01T00:00:00Z' WHERE collector=?", (n,))

    def test_only_stale_blocks(self):
        self.first()
        self.old("prices")
        fresh.start({"shop": "M1", "max_age": 10}, wait=True)
        self.assertEqual(self.runs(), ["prices"])

    def test_sold_out_sku_is_not_asked_forever(self):
        """Озон перестал возвращать распроданный товар: повторное открытие «Цен» ничего не собирает."""
        self.first()
        skus = sorted({r["sku"] for r in db.rows("SELECT sku FROM snap_stock_cluster")})[:2]
        db.connect().execute("DELETE FROM snap_stock_cluster WHERE sku=?", (skus[0],))
        stocks._asked.clear()
        real = Spy._v1_analytics_stocks
        Spy._v1_analytics_stocks = lambda m, b, q, r: {"items": [
            i for i in real(m, b, q, r)["items"] if i["sku"] != skus[0]]}
        try:
            for _ in range(2):
                fresh.start({"shop": "M1", "max_age": 10, "skus": skus}, wait=True)
        finally:
            Spy._v1_analytics_stocks = real
        self.assertEqual(self.runs(), ["stocks_cluster"])

    def test_other_batch_while_collecting(self):
        """Партию сменили во время сбора: остатки второй собираются следом, ready ждёт их."""
        self.first()
        skus = sorted({r["sku"] for r in db.rows("SELECT sku FROM snap_stock_cluster")})
        asked, second = [], []
        real = Spy._v1_analytics_stocks

        def spy(mock, b, q, r):
            asked.append([int(x) for x in b["skus"]])
            if len(asked) == 1:
                second.append(fresh.start({"shop": "M1", "max_age": 0, "skus": skus[1:2]}))
            return real(mock, b, q, r)

        Spy._v1_analytics_stocks = spy
        try:
            st = fresh.start({"shop": "M1", "max_age": 0, "skus": skus[:1]}, wait=True)
        finally:
            Spy._v1_analytics_stocks = real
        self.assertEqual(asked, [skus[:1], skus[1:2]])
        self.assertFalse(second[0]["ready"])
        self.assertTrue(st["ready"])

    def test_report_after_main_blocks(self):
        """report: короткий отчёт «Оплачено покупателем» — после основных блоков, не чаще раза в полчаса."""
        self.first()
        self.old("fbo_report")
        asked = []
        real = Spy._v1_report_postings_create

        def spy(mock, b, q, r):
            asked.append(b["filter"])
            return real(mock, b, q, r)

        Spy._v1_report_postings_create = spy
        try:
            st = fresh.start({"shop": "M1", "max_age": 0, "report": 1}, wait=True)
            fresh.start({"shop": "M1", "max_age": 10, "report": 1}, wait=True)
        finally:
            Spy._v1_report_postings_create = real
        self.assertEqual(self.runs(), ["postings,stocks_cluster,prices", "fbo_report"])
        self.assertEqual(len(asked), 1)
        days = config.now_utc() - timedelta(days=fresh.REPORT_DAYS, minutes=5)
        self.assertGreater(asked[0]["processed_at_from"], config.iso(days))
        self.assertEqual((st["report"]["running"], st["report"]["error"]), (False, None))
        self.assertFalse(db.rows("SELECT 1 FROM hist_posting_item WHERE customer_price IS NULL"))

    def test_same_price_keeps_time(self):
        """Повторный снимок в том же слоте не сдвигает время, когда цену увидели впервые."""
        self.first()
        c = db.connect()
        c.execute("UPDATE snap_price SET snapshot_at='2026-01-01T00:00:00Z'")
        one = db.rows("SELECT product_id p FROM snap_price LIMIT 1")[0]["p"]
        c.execute("UPDATE snap_price SET price=price+100 WHERE product_id=?", (one,))
        slot = db.rows("SELECT slot FROM snap_price LIMIT 1")[0]["slot"]
        self.real("M1", "prices", trigger="fresh", slot=slot, extra={"fresh": True}, opener=Spy(), sleep=NOSLEEP)
        moved = {r["product_id"] for r in db.rows("SELECT product_id FROM snap_price WHERE snapshot_at>'2026-01-02'")}
        self.assertEqual(moved, {one})

    def test_archived_cards_are_not_asked(self):
        self.first()
        c = db.connect()
        c.execute("INSERT INTO dim_product (shop, product_id, sku, is_archived, collected_at) "
                  "VALUES ('M1', 777, 7777, 1, '2026-01-01T00:00:00Z')")
        c.execute("INSERT INTO dim_sku (shop, sku, product_id) VALUES ('M1', 7777, 777)")
        today = config.now_msk().strftime("%Y-%m-%d")
        self.assertNotIn(7777, rfbs.live_skus("M1", today))
        self.assertEqual(set(rfbs.live_skus("M1", today)) | {7777}, set(rfbs.active_skus("M1")))
        c.execute("INSERT INTO snap_stock_cluster (shop, date_msk, sku, cluster_id, warehouse_id, available) "
                  "VALUES ('M1', ?, 7777, 1, 1, 5)", (today,))
        self.assertIn(7777, rfbs.live_skus("M1", today))         # в архиве, но на складе ещё лежит

    def test_background_ready(self):
        self.first()
        fresh.start({"shop": "M1", "max_age": 0})
        for _ in range(200):
            st = fresh.status({"shop": "M1"})
            if st["ready"] and not st["running"]:
                break
            time.sleep(.05)
        self.assertTrue(st["ready"])
        self.assertLess(st["age_min"], 1)
