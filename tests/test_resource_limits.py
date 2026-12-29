"""Прерывание реального runner на искусственных ожиданиях, без обращений к Ozon."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from unittest.mock import patch

from tests.base import DataTest
from ozondata import collectors, db, finance, http, mart, runner


class Cancellation(DataTest):
    def setUp(self):
        super().setUp()
        self.code = self.add_shops(1)[0]
        self.entered = threading.Event()
        self.release = threading.Event()
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.worker.shutdown)
        self.addCleanup(self.release.set)

    def start(self, fn):
        block = collectors.Collector("test", "Тест", "test", "snapshot", "daily", fn)
        p = patch.object(collectors, "select", return_value=[block])
        p.start()
        self.addCleanup(p.stop)

        def collect():
            try:
                return runner.run(self.code, "test")
            finally:
                db.close_all()
        return self.worker.submit(collect)

    def check_stop(self, job):
        self.assertTrue(self.entered.wait(5))
        rid = runner.current()["run_id"]
        self.assertEqual(runner.stop(run_id=rid), [rid])
        result = job.result(timeout=2)
        self.assertEqual(result["status"], "stopped")
        self.assertNotIn(rid, runner.stopping())
        self.assertFalse(runner.busy_shops())
        self.assertEqual(db.rows("SELECT status FROM runs WHERE run_id=?", (rid,))[0]["status"], "stopped")

    def test_network_stop_before_reply(self):
        late = threading.Event()
        done = threading.Event()

        def opener(*args):
            self.entered.set()
            self.release.wait(8)
            done.set()
            raise TimeoutError()

        def fetch(ctx):
            http.request("https://example.invalid/", opener=opener, sleep=ctx.seller.sleep)
            late.set()

        with patch.object(mart, "rebuild") as rebuild:
            self.check_stop(self.start(fetch))
            self.assertFalse(done.is_set())
            rebuild.assert_not_called()
            self.release.set()
            self.assertTrue(done.wait(2))
            self.assertFalse(late.is_set())

    def test_wait_for_other_run(self):
        def block(ctx):
            self.entered.set()
            return 1
        with runner._fin_lock(self.code):
            job = self.start(block)
            self.assertTrue(self.entered.wait(5))
            time.sleep(.1)
            self.check_stop(job)

    def test_stop_long_sql_during_finish(self):
        def query(*args):
            self.entered.set()
            db.rows("""WITH RECURSIVE cnt(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM cnt
                       WHERE x<100000000) SELECT sum(x) FROM cnt""")
        with patch.object(mart,"rebuild",side_effect=query), patch.object(runner,"derived") as after:
            self.check_stop(self.start(lambda ctx: 1))
            after.assert_not_called()

    def test_cancel_replacement_preserves_previous_day(self):
        c = db.connect()
        item = dict(shop=self.code, date_msk="2026-12-15", accrual_id=1, line="total", kind="total", amount=80)
        db.upsert("hist_accrual",[item])
        stop = threading.Event()
        with self.assertRaises(http.Stopped), db.cancellable(stop), db.transaction(c):
            c.execute("DELETE FROM hist_accrual")
            db.upsert("hist_accrual",[dict(item,amount=100)])
            stop.set()
        self.assertEqual(db.rows("SELECT amount FROM hist_accrual"),[{"amount":80}])
        self.assertFalse(c.in_transaction)


class FinanceCache(DataTest):
    def test_finish_pending_days_only_after_success(self):
        shop = self.add_shops(1)[0]
        old, recent = "2026-09-01", "2026-10-01"
        db.upsert("fin_days", [dict(shop=shop, date_msk=d, revision="v1", mart_pending=1)
                               for d in (old, recent)])

        def rebuild(code, start, end, history):
            if start <= recent <= end:
                db.upsert("fin_days", [dict(shop=code, date_msk=recent, revision="v2", mart_pending=1)])
            return 0

        with patch.object(mart, "_period", side_effect=rebuild) as batch:
            mart.rebuild(shop, old, recent)
            self.assertEqual(batch.call_count, 3)
        self.assertEqual(db.rows("SELECT date_msk FROM fin_days WHERE mart_pending=1"), [{"date_msk": recent}])


    def test_shared_period_and_revision(self):
        shop = self.add_shops(1)[0]
        a,b = "2026-12-14","2026-12-15"
        for i,d in enumerate((a,b)):
            db.upsert("hist_accrual",[dict(shop=shop,date_msk=d,accrual_id=i,line="total",kind="total",amount=25)])
            db.upsert("fin_days",[dict(shop=shop,date_msk=d,revision="v1")])
        self.assertEqual(finance.summary(shop,a,b)["payout"],50)
        with patch.object(finance,"decompose",wraps=finance.decompose) as splits:
            self.assertEqual(finance.summary(shop,b,b)["payout"],25)
            splits.assert_not_called()
            with db.transaction(db.connect()):
                db.upsert("hist_accrual",[dict(shop=shop,date_msk=b,accrual_id=1,line="total",kind="total",amount=40)])
                db.upsert("fin_days",[dict(shop=shop,date_msk=b,revision="v2")])
            self.assertEqual(finance.summary(shop,a,b)["payout"],65)
            self.assertEqual(splits.call_count,1)


class Workload(DataTest):
    def test_separate_and_combined(self):
        """Каждый блок отдельно на заполненной базе и оба магазина вместе. Только демо-ответы."""
        from ozondata import competitors, shops
        from ozondata.mock import MockOzon
        codes = self.add_shops(2, perf=True)
        for code in codes:
            shops.set_caps(code, dict(seller=True, premium_pro=True, ads=True, ads_cpc=True,
                                      ads_cpo=True, reviews=True, questions=True))
            competitors.save(code, "test", "100001", marketplace="wb")

        def check(shop, expected, schedule=None):
            result = runner.run(shop, "all", opener=MockOzon(reviews=True), sleep=lambda _: None, schedule=schedule)
            self.assertEqual(result["status"], "ok", result["summary"])
            self.assertEqual(len(result["items"]), expected)
            self.assertTrue(all(row["status"] == "ok" for row in result["items"]), result["summary"])

        blocks = collectors.select()
        check("all", 2 * len(blocks))
        with patch.object(mart, "_card_history", wraps=mart._card_history) as card:
            for block in blocks:
                with self.subTest(collector=block.name), patch.object(collectors, "select", return_value=[block]):
                    card.reset_mock()
                    check(codes[0], 1)
                    self.assertLessEqual(card.call_count, 1)
        for plan in ("prices", "daily"):
            check("all", 2 * len(collectors.select(schedule=plan)), plan)
        check("all", 2 * len(blocks))
        self.assertFalse(runner.busy_shops())

    def test_skip_unrelated_work(self):
        from ozondata import discount, events, supply
        from ozondata.mock import MockOzon
        code = self.add_shops(1)[0]
        with patch.object(events, "rebuild") as ev, patch.object(discount, "rebuild") as disc, \
                patch.object(supply, "rebuild") as deliveries, patch.object(mart, "rebuild") as rebuild:
            r = runner.run(code, "finance", opener=MockOzon(), sleep=lambda _: None)
            self.assertEqual(r["status"], "ok", r["summary"])
            ev.assert_not_called()
            disc.assert_not_called()
            deliveries.assert_not_called()
            rebuild.assert_called_once()

    def test_finance_pages_and_repeated_cursor(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from ozondata.collectors import finance as fc
        ctx = SimpleNamespace(code=self.add_shops(1)[0], seller=Mock())
        day = "2026-12-15"

        def page(i, cursor):
            return {"last_id": cursor, "accruals": [{"accrual_id": i, "date": day,
                    "total_amount": {"amount": "20.00", "currency": "RUB"}}]}

        ctx.seller.post.side_effect = [page(1, "a"), page(2, "")]
        fc._load_day(ctx, day, set())
        self.assertEqual(db.rows("SELECT accruals FROM fin_days"), [{"accruals": 2}])
        db.connect().execute("UPDATE fin_days SET mart_pending=0")
        ctx.seller.post.side_effect = [page(2, "a"), page(1, "")]      # то же самое в другом порядке
        self.assertEqual(fc._load_day(ctx, day, set()), 2)
        self.assertEqual(db.rows("SELECT mart_pending FROM fin_days"), [{"mart_pending": 0}])
        ctx.seller.post.side_effect = [page(1, "")]                    # начисление убрали — день новый
        fc._load_day(ctx, day, set())
        self.assertEqual(db.rows("SELECT mart_pending, accruals FROM fin_days"), [{"mart_pending": 1, "accruals": 1}])
        ctx.seller.post.side_effect = [page(1, "a"), page(2, "")]
        fc._load_day(ctx, day, set())
        ctx.seller.post.side_effect = [page(3, "b"), page(4, "b")]
        with self.assertRaises(http.ApiError):
            fc._load_day(ctx, day, set())
        self.assertEqual(db.rows("SELECT DISTINCT accrual_id FROM hist_accrual ORDER BY 1"),
                         [{"accrual_id": 1}, {"accrual_id": 2}])
