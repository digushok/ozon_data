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

        def rebuild(code, start, end):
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
