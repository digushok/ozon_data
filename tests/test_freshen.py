"""Перед выгрузкой: данные старше 30 минут сначала собираются — только нужные и только если период ещё может измениться."""
from datetime import timedelta

from tests.base import DataTest
from ozondata import config, db, freshen as FR, runner, server
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731


class FreshenTest(DataTest):
    def setUp(self):
        super().setUp()
        self.add_shops(1)
        FR._jobs.clear()
        self.real, self.calls = runner.run, []

        def run(shop, what, **k):
            self.calls.append((shop, sorted(what.split(",")), k["extra"]))
            return self.real(shop, what, opener=self.ozon, sleep=NOSLEEP, **k)
        self.ozon = MockOzon()
        runner.run = run
        self.addCleanup(setattr, runner, "run", self.real)

    def seen(self, minutes, *names, trigger="schedule", status="ok", outcome="data"):
        """Блоки собраны столько минут назад."""
        t = config.iso(config.now_utc() - timedelta(minutes=minutes))
        rid = db.insert("runs", {"trigger": trigger, "started_at": t, "status": "ok", "shops": "M1", "what": "x"})
        db.upsert("run_methods", [{"run_id": rid, "shop": "M1", "collector": n, "started_at": t, "status": status,
                                   "outcome": outcome} for n in names])

    @staticmethod
    def day(back):
        return (config.now_msk() - timedelta(days=back)).strftime("%Y-%m-%d")

    def todo(self, tables, to=None, **kw):
        want, mart = FR.needs(dict({"kind": "tables", "tables": tables, "to": to}, **kw))
        return FR.stale("M1", want, mart)[0]

    def test_half_an_hour(self):
        self.seen(29, "postings", "fbo_report")
        self.assertEqual(self.todo(["hist_posting"]), [])
        self.assertIsNone(server.api_export_fresh({"kind": "tables", "tables": ["hist_posting"]})["job"])
        db.connect().execute("DELETE FROM run_methods")
        self.seen(30, "postings", "fbo_report", "stocks_cluster")
        self.assertEqual(self.todo(["hist_posting"]), ["postings", "fbo_report"])

    def test_only_if_period_can_change(self):
        self.seen(50, "postings", "fbo_report", "prices", "stocks_cluster", "supply_orders")
        self.assertEqual(self.todo(["snap_price"], self.day(1)), [])            # прошлый снимок задним числом не меняется
        self.assertEqual(self.todo(["snap_price"], self.day(0)), ["prices"])
        self.assertEqual(self.todo(["hist_posting"], self.day(20)), ["postings", "fbo_report"])   # статусы ещё меняются
        self.assertEqual(self.todo(["hist_posting"], self.day(40)), [])
        self.assertEqual(self.todo(["hist_supply_order"], self.day(40)), ["supply_orders"])
        self.assertEqual(self.todo(["hist_posting", "snap_price"], self.day(1)), ["postings", "fbo_report"])

    def test_partial_and_uncounted_runs(self):
        """Короткий сбор «Цен» — не весь период; после сбора без пересчёта витрина старая."""
        self.seen(50, *FR._registry())
        self.seen(5, "postings", "prices", trigger="fresh")
        self.assertEqual(self.todo(["hist_posting", "snap_price"]), ["postings", "fbo_report"])
        self.seen(5, "postings", "prices", trigger="export")
        self.assertEqual(self.todo(["hist_posting", "snap_price"]), ["fbo_report"])
        self.assertIn("postings", self.todo(["mart_daily_sku"]))
        self.seen(4, *FR._registry(), trigger="export_mart")
        self.assertEqual(self.todo(["mart_daily_sku", "events"]), [])

    def test_no_access_not_repeated_and_public_never(self):
        self.seen(5, "reviews", status="skipped", outcome="no_access")
        self.assertEqual(self.todo(["hist_review"]), [])
        self.assertEqual(FR.needs({"kind": "tables", "tables": ["snap_competitor_price"]})[0], {})
        self.assertFalse(any(n.startswith("competitors") for n in FR.needs({"kind": "tables", "tables": ["all"]})[0]))

    def test_never_collected_is_left_to_usual_run(self):
        r = FR.start({"kind": "tables", "tables": ["hist_posting"]})
        self.assertIsNone(r["job"])
        self.assertIn("Shop1", r["notes"][0])
        self.assertEqual(self.calls, [])

    def test_bytime_and_stockflow(self):
        b = {"kind": "bytime", "from": self.day(1) + "T10:00", "to": self.day(0) + "T23:00"}
        self.assertEqual(set(FR.needs(dict(b, blocks=["orders"]))[0]), {"postings"})
        self.assertEqual(set(FR.needs(dict(b, step="orders"))[0]), {"postings", "fbo_report"})
        self.assertEqual(set(FR.needs(dict(b, blocks=["stock", "prices"]))[0]), {"stocks_cluster", "prices", "price_details"})
        for bad in (dict(b, blocks=[]), {"kind": "stockflow", "group": "нет"}, {"kind": "x"}, {"kind": "tables", "tables": ["нет"]}):
            with self.assertRaises(ValueError, msg=str(bad)):
                FR.start(bad)

    def test_every_needed_block_exists(self):
        reg = FR._registry()
        for t in db.TABLES:
            self.assertLessEqual(set(FR.needs({"kind": "tables", "tables": [t["name"]]})[0]), set(reg), t["name"])
        self.assertLessEqual({n for v in FR.BLOCKS.values() for n in v} | set(FR.WINDOW), set(reg))

    def test_collects_then_done(self):
        self.real("M1", "products,postings,fbo_report,prices", opener=self.ozon, sleep=NOSLEEP)
        db.connect().execute("UPDATE run_methods SET started_at=?", (config.iso(config.now_utc() - timedelta(hours=1)),))
        b = {"kind": "tables", "tables": ["hist_posting", "snap_price"]}
        r = FR.start(b, wait=True)
        self.assertEqual(self.calls, [("M1", ["fbo_report", "postings", "prices"], {"export": True, "mart": False})])
        self.assertEqual(len(r["titles"]), 3)
        st = server.api_export_fresh_status({"job": r["job"]})
        self.assertEqual((st["state"], st["pct"], st["notes"]), ("done", 100, []))
        # «prices» — ещё и группа: лишние блоки не собирались
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM run_methods WHERE run_id=(SELECT MAX(run_id) FROM runs)")[0]["n"], 3)
        self.assertIsNone(FR.start(b)["job"])

    def test_mart_is_recounted_only_when_asked(self):
        self.real("M1", "products,postings,fbo_report", opener=self.ozon, sleep=NOSLEEP)
        def old():
            db.connect().execute("UPDATE run_methods SET started_at=?", (config.iso(config.now_utc() - timedelta(hours=1)),))
            db.connect().execute("DELETE FROM mart_daily_sku")
        old()
        FR.start({"kind": "tables", "tables": ["hist_posting"]}, wait=True)
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM mart_daily_sku")[0]["n"], 0)
        old()
        FR.start({"kind": "tables", "tables": ["mart_daily_sku"]}, wait=True)
        self.assertGreater(db.rows("SELECT COUNT(*) n FROM mart_daily_sku")[0]["n"], 0)

    def test_failure_is_told(self):
        self.seen(60, "postings")

        def boom(*a, **k):
            raise RuntimeError("нет связи")
        runner.run = boom
        r = FR.start({"kind": "bytime", "from": self.day(1) + "T10:00", "to": self.day(0) + "T23:00", "blocks": ["orders"]}, wait=True)
        st = FR.status({"job": r["job"]})
        self.assertEqual(st["state"], "done")
        self.assertIn("нет связи", st["notes"][0])
        self.assertEqual(FR.status({"job": "нет"})["state"], "gone")
