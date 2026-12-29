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
        config.save_settings({"price_every_hours": 3, "refresh_every_hours": 0})
        calls = []

        def fake_run(code, what, trigger, slot, schedule, extra=None):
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


    def test_hourly_refresh(self):
        self.add_shops(1)
        calls = []

        def fake_run(code, what, trigger, slot, schedule, extra=None):
            calls.append((schedule, slot))
            return {"status": "ok", "run_id": len(calls)}

        t = lambda h, m=0: datetime(2026, 12, 4, h, m, tzinfo=config.MSK)  # noqa: E731
        scheduler.tick(t(5), run=fake_run)          # до первого ежедневного повтора нет
        self.assertEqual(calls, [("prices", "2026-12-04T05:00")])
        scheduler.tick(t(6, 30), run=fake_run)      # ежедневный заменяет повтор своего часа
        scheduler.tick(t(6, 40), run=fake_run)
        self.assertEqual([c[0] for c in calls[1:]], ["prices", "daily"])
        scheduler.tick(t(7), run=fake_run)
        self.assertEqual(calls[3:], [("prices", "2026-12-04T07:00"), ("refresh", "2026-12-04T07:00")])

    def test_refresh_skips_public_sites_and_old_settings(self):
        from ozondata import collectors
        names = {c.name for c in collectors.select("all", "refresh")}
        self.assertIn("postings", names)
        self.assertIn("finance", names)
        self.assertFalse(names & {"competitors_wb", "competitors_ozon", "prices"})
        config.write_json(config.SETTINGS_PATH, {"price_every_hours": 3})     # настройки прошлой версии
        self.assertEqual(config.settings()["price_every_hours"], 1)
        config.save_settings({"price_every_hours": 3})
        self.assertEqual(config.settings()["price_every_hours"], 3)

    def test_refresh_keeps_only_stock_raw(self):
        self.add_shops(1)
        r = runner.run("M1", "products,postings,stocks_cluster", schedule="refresh", opener=MockOzon(),
                       sleep=lambda s: None)
        methods = {x["method"] for x in db.rows("SELECT method FROM raw_responses WHERE run_id=?", (r["run_id"],))}
        self.assertEqual(methods, {"/v1/analytics/stocks"})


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


class ParallelRunTest(DataTest):
    def _slow_m1(self, what="products"):
        """Запуск M1 в потоке, который стоит на первом запросе, пока не отпустят."""
        import threading
        started, release = threading.Event(), threading.Event()
        mock = MockOzon()

        def slow(req, timeout=None):
            if threading.current_thread().name == "slow-M1" and not release.is_set():
                started.set()
                release.wait(20)
            return mock(req, timeout)
        out = {}
        t = threading.Thread(target=lambda: out.update(r=runner.run("M1", what, opener=slow, sleep=lambda s: None)),
                             name="slow-M1")
        t.start()
        self.assertTrue(started.wait(20))
        return t, release, mock, out

    def test_other_shop_runs_while_first_collects(self):
        """Пока собирается один магазин, другой собирается одновременно, не дожидаясь."""
        self.add_shops(2)
        t, release, mock, _ = self._slow_m1()
        self.assertEqual(runner.busy_shops(), ["M1"])
        r = runner.run("M2", "products", opener=mock, sleep=lambda s: None)    # не ждёт M1
        self.assertEqual(r["status"], "ok", r["summary"])
        self.assertTrue(any(k.startswith("M1#") for k in runner.current()["active"]))  # состояние M1 не сброшено
        release.set()
        t.join(30)
        self.assertEqual(runner.busy_shops(), [])
        self.assertIsNone(runner.current()["run_id"])

    def test_same_shop_second_run_while_first_collects(self):
        """Тот же магазин: второй сбор запускается во время первого; другие шаги идут сразу,
        шаг, который уже идёт в первом, второй дожидается и не повторяет."""
        import threading
        from ozondata import progress, server
        self.add_shops(1)
        t, release, mock, out = self._slow_m1("products")
        orig_bg = server._bg
        server._bg = lambda name, fn: None          # сам запуск — ниже, с демо-Озоном теста
        try:
            res = server.api_collect({"shop": "M1", "what": "prices"})   # больше не «уже идёт сбор»
        finally:
            server._bg = orig_bg
        self.assertNotIn("error", res)
        self.assertEqual(res["parallel"], ["M1"])
        r2 = runner.run("M1", "prices", opener=mock, sleep=lambda s: None)  # не ждёт первый сбор
        self.assertIn(r2["status"], ("ok", "partial"), r2["summary"])
        self.assertTrue(t.is_alive())                                     # первый ещё стоит
        # третий — тот же шаг «товары»: дождётся первого и не будет собирать заново
        out3 = {}
        t3 = threading.Thread(target=lambda: out3.update(r=runner.run("M1", "products", opener=mock,
                                                                       sleep=lambda s: None)))
        t3.start()
        t3.join(1.0)
        self.assertTrue(t3.is_alive())                                    # ждёт свой шаг
        snap = [p for p in progress.snapshot().values() if p["shop"] == "M1"]
        self.assertGreaterEqual(len(snap), 2)                             # шкала у каждого сбора своя
        release.set()
        t.join(30)
        t3.join(30)
        self.assertEqual(out["r"]["status"], "ok", out["r"]["summary"])
        items = out3["r"]["items"]
        self.assertTrue(items and all(x["outcome"] == "parallel" for x in items), items)
        self.assertIn("параллельным", out3["r"]["summary"])
        self.assertEqual(out3["r"]["status"], "ok")
        self.assertEqual(runner.busy_shops(), [])
        self.assertEqual(progress.snapshot(), {})
        self.assertIsNone(runner.current()["run_id"])

    def test_shared_rate_limiter(self):
        """Два сбора одного магазина делят один ограничитель запросов (лимит Озона — на ключ)."""
        from ozondata.clients import SellerClient
        shop = {"code": "M1", "client_id": "777", "api_key": "k"}
        self.assertIs(SellerClient(shop, 1).limiter, SellerClient(shop, 2).limiter)


class StopRunTest(DataTest):
    def test_stop_button_interrupts_run(self):
        """«Остановить»: сбор прерывается на следующем запросе, остальные блоки не собираются, запуск — stopped,
        витрина считается за собранное; другой сбор того же магазина не трогается."""
        import threading
        from ozondata import progress, server
        self.add_shops(1)
        shops.set_caps("M1", {"seller": True, "premium_pro": True})
        started, release = threading.Event(), threading.Event()
        mock = MockOzon()

        def slow(req, timeout=None):      # блоки идут в своих потоках — стоит первый же запрос сбора
            if not release.is_set():
                started.set()
                release.wait(20)
            return mock(req, timeout)
        out = {}
        t = threading.Thread(target=lambda: out.update(r=runner.run("M1", "all", opener=slow, sleep=lambda s: None)),
                             name="slow-M1")
        t.start()
        self.assertTrue(started.wait(20))
        rid = next(p["run_id"] for p in progress.snapshot().values())
        self.assertEqual(server.api_collect_stop({"run_id": rid})["stopped"], [rid])
        self.assertIn(rid, server.api_progress(None)["stopping"])
        release.set()                      # запрос, который уже шёл, заканчивается — дальше не идём
        t.join(30)
        self.assertFalse(t.is_alive())
        r = out["r"]
        self.assertEqual(r["status"], "stopped", r["summary"])
        self.assertIn("остановлен", r["summary"])
        n_all = len(__import__("ozondata.collectors", fromlist=["select"]).select("all"))
        self.assertLess(len(r["items"]), n_all)                  # дальше блоки не собирались
        self.assertEqual(db.rows("SELECT status FROM runs WHERE run_id=?", (rid,))[0]["status"], "stopped")
        self.assertEqual(runner.busy_shops(), [])
        self.assertEqual(runner.stopping(), [])
        self.assertEqual(server.api_collect_stop({})["stopped"], [])   # нечего останавливать

    def test_stoppable_sleep(self):
        import threading
        from ozondata import http
        ev = threading.Event()
        f = http.stoppable(lambda d: None, ev)
        f(1)
        f.check()
        ev.set()
        with self.assertRaises(http.Stopped):
            f(1)
        with self.assertRaises(http.Stopped):
            http.check_stop(f)
        g = http.stoppable(__import__("time").sleep, ev)          # настоящая пауза прерывается сразу
        with self.assertRaises(http.Stopped):
            g(60)


class ParallelCollectorsTest(DataTest):
    def test_blocks_of_one_shop_run_in_parallel_with_order(self):
        """Блоки магазина идут одновременно, но «Товары» — раньше всех, «Заказы» — раньше возвратов, остатков и
        записи отчёта ЛК (заказывается он сразу, пока грузятся заказы), рекламные блоки — друг за другом; итог тот же, что при сборе по очереди."""
        import threading
        import time as _t
        self.add_shops(1)
        shops.set_caps("M1", {"seller": True, "premium_pro": True, "ads": True, "ads_cpc": True, "ads_cpo": True})
        mock, lock = MockOzon(), threading.Lock()
        first, last, live, peak = {}, {}, set(), [0]

        def opener(req, timeout=None):
            c = getattr(runner._tl, "collector", None)
            now = _t.monotonic()
            with lock:
                first.setdefault(c, now)
                live.add(c)
                peak[0] = max(peak[0], len(live))
            _t.sleep(0.01)
            try:
                return mock(req, timeout)
            finally:
                with lock:
                    last[c] = _t.monotonic()
                    live.discard(c)
        from unittest import mock as um
        from ozondata.collectors import fbo_report
        written, parse = [], fbo_report.parse_csv
        with um.patch.object(fbo_report, "parse_csv", side_effect=lambda *a: (written.append(_t.monotonic()), parse(*a))[1]):
            r = runner.run("M1", "all", opener=opener, sleep=lambda s: None)
        self.assertIn(r["status"], ("ok", "partial"), r["summary"])
        self.assertLess(first["fbo_report"], last["postings"])
        self.assertGreaterEqual(min(written), last["postings"])
        self.assertGreater(peak[0], 1)                                   # блоки шли одновременно
        for c in first:
            if c not in ("products", None):
                self.assertGreaterEqual(first[c], last["products"], c)
        for c in ("returns", "stocks_cluster"):
            if c in first:
                self.assertGreaterEqual(first[c], last["postings"], c)
        names = [x["collector"] for x in r["items"]]
        self.assertEqual(names, [c.name for c in __import__("ozondata.collectors", fromlist=["x"]).select("all")])
        perf = [c for c in first if c and c.startswith("ad")]
        spans = sorted((first[c], last[c]) for c in perf)
        for (a1, b1), (a2, b2) in zip(spans, spans[1:]):
            self.assertLessEqual(b1, a2 + 0.005)                         # реклама — по очереди

    def test_slow_method_does_not_hold_others(self):
        """Ожидание метода с паузой 61 с не задерживает остальные запросы того же ключа."""
        from ozondata import http
        waits = []
        lim = http.RateLimiter(20.0, {"/slow": 61})
        lim.wait("/slow", sleep=lambda d: None)
        lim.wait("/slow", sleep=lambda d: waits.append(("slow", d)))
        lim2_waits = []
        lim.wait("/fast", sleep=lambda d: lim2_waits.append(d))
        self.assertTrue(waits and waits[0][1] > 55)
        self.assertTrue(all(d < 1 for d in lim2_waits), lim2_waits)
