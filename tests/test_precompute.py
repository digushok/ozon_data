from unittest.mock import patch
from tests.base import DataTest
from ozondata import db, finance, server, finance_precompute as bg


class Prepared(DataTest):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.add_shops(2)
        self.lo, self.hi = "2026-12-01", "2026-12-02"
        self.q = {"shop": self.a, "from": self.lo, "to": self.hi}
        for shop in (self.a, self.b):
            for i, d in enumerate((self.lo, self.hi)):
                db.upsert("fin_days", [dict(shop=shop, date_msk=d, revision="a")])
                db.upsert("hist_accrual", [dict(shop=shop, date_msk=d, accrual_id=i, line="total",
                                                kind="total", amount=10+i)])

    def test_prepares_during_collection(self):
        from threading import Event, Thread
        from ozondata import runner
        stop, done = Event(), Event()
        real = bg.prepare

        def prepare(shop, row, sig):
            ok = real(shop, row, sig)
            if ok and all(not bg.missing(code, sig) for code in (self.a, self.b)):
                done.set()
            return ok

        with patch.object(runner, "busy_shops", return_value=[self.a]), patch.object(bg, "prepare", side_effect=prepare):
            thread = Thread(target=bg.run, args=(stop,), daemon=True)
            thread.start()
            try:
                self.assertTrue(done.wait(10))
                r = server.api_finance(self.q)
                self.assertEqual(r["summary"]["payout"], 21)
                self.assertNotIn("updating", r)
            finally:
                stop.set()
                bg.wake.set()
                thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_report_stays_open_while_collecting(self):
        """Сбор перезагрузил день: до пересчёта витрины отчёт — по прошлой загрузке, а не «Идёт сбор данных…»."""
        from ozondata import runner
        sig = bg.signature()
        for row in bg.missing(self.a, sig):
            bg.prepare(self.a, row, sig)
        db.upsert("mart_daily_sku", [dict(shop=self.a, sku=1, date_msk=self.hi, fin_payout=11, profit=5)])
        db.upsert("hist_accrual", [dict(shop=self.a, date_msk=self.hi, accrual_id=1, line="total", kind="total", amount=99)])
        db.upsert("fin_days", [dict(shop=self.a, date_msk=self.hi, revision="b", mart_pending=1)])
        self.assertEqual(bg.missing(self.a, sig), [])         # новые суммы — вместе с новой витриной
        with patch.object(runner, "busy_shops", return_value=[self.a]):
            r = server.api_finance(self.q)
            self.assertEqual(r["summary"]["payout"], 21)
            self.assertEqual(r["updating"], {"busy": True, "skipped": 0, "old": 1})
            # новый день, которого в витрине ещё не было: без него, а не с прибылью без себестоимости
            db.upsert("fin_days", [dict(shop=self.a, date_msk="2026-12-03", revision="a", mart_pending=1)])
            r = server.api_finance(dict(self.q, to="2026-12-03"))
            self.assertEqual(r["summary"]["payout"], 21)
            self.assertEqual(r["updating"]["skipped"], 1)
            self.assertIn("waiting", server.api_finance({"shop": self.a, "from": "2026-12-03", "to": "2026-12-03"}))
        self.assertIn("notice", server.api_finance({"shop": self.a, "from": "2026-12-03", "to": "2026-12-03"}))
        db.connect().execute("UPDATE fin_days SET mart_pending=0")
        for row in bg.missing(self.a, sig):
            bg.prepare(self.a, row, sig)
        r = server.api_finance(self.q)
        self.assertEqual(r["summary"]["payout"], 109)
        self.assertNotIn("updating", r)

    def test_persistent(self):
        expected = finance.summary(self.a, self.lo, self.hi)
        self.assertIn("waiting", server.api_finance(self.q))
        sig = bg.signature()
        for row in bg.missing(self.a, sig):
            self.assertTrue(bg.prepare(self.a, row, sig))
        db.close_all()
        finance._cache.clear()
        queries = []
        db.connect().set_trace_callback(queries.append)
        with patch.object(finance, "_totals", side_effect=AssertionError):
            self.assertEqual(server.api_finance(self.q)["summary"], expected)
            self.assertEqual(server.api_finance(dict(self.q, to=self.lo))["summary"]["payout"], 10)
            self.assertIn("waiting", server.api_finance(dict(self.q, shop=self.b)))
        self.assertFalse(any("hist_accrual" in s for s in queries))
        self.assertFalse(bg.missing(self.a, sig))
        db.upsert("dim_accrual_type", [dict(type_id=200, name="new")])
        self.assertIn("waiting", server.api_finance(self.q))

    def test_changed_day(self):
        sig = bg.signature()
        rows = bg.missing(self.a, sig)
        db.upsert("fin_days", [dict(shop=self.a, date_msk=self.hi, revision="b")])
        self.assertFalse(bg.prepare(self.a, rows[0], sig))
        self.assertTrue(bg.prepare(self.a, rows[1], sig))
        self.assertEqual(len(bg.missing(self.a, sig)), 1)
        self.assertIn("waiting", server.api_finance(self.q))      # итогов за этот день ещё не было
        self.assertIn("notice", server.api_finance(dict(self.q, to="2026-11-30")))