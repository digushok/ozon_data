"""Ускорение сборов и расчётов (2.15.0): то же самое, что раньше, но без лишней работы."""
import threading
import time
import types
from datetime import datetime, timedelta
from unittest import mock

from tests.base import DataTest
from ozondata import config, db, events, mart, runner, scheduler, shops
from ozondata.collectors import ads, analytics, fbo_report, orders, util
from ozondata.collectors import supply as supply_col
from ozondata.http import Stopped
from ozondata.mock import MockOzon, supply_order


def dump(table, skip=("collected_at",)):
    cols = [c[0] for c in db.TABLE_BY_NAME[table]["columns"] if c[0] not in skip]
    return db.connect().execute("SELECT %s FROM %s ORDER BY %s" % (
        ", ".join(cols), table, ", ".join(db.TABLE_BY_NAME[table]["key"]))).fetchall()


class DbTest(DataTest):
    def test_stream_same_names_and_changed(self):
        self.assertEqual(db.rows("SELECT 1 a, 2 b, 3 a"), [{"a": 1, "b": 2}])
        self.assertEqual(list(db.tuples("SELECT 1, 2")), [(1, 2)])
        row = {"shop": "M1", "sku": 1, "cost": 5}
        self.assertEqual(db.changed("dim_cost", [row], ["cost"]), [(row, None)])
        db.upsert("dim_cost", [dict(row)])
        self.assertEqual(db.changed("dim_cost", [row], ["cost"]), [])
        (new, old), = db.changed("dim_cost", [dict(row, cost=6)], ["cost"])
        self.assertEqual((new["cost"], old["cost"]), (6, 5))
        self.assertEqual(db.changed("dim_cost", [], ["cost"]), [])


class AheadTest(DataTest):
    def ctx(self):
        from contextlib import nullcontext
        return types.SimpleNamespace(io=nullcontext)

    def test_all_items_together(self):
        live, peak, lock = [0], [0], threading.Lock()

        def source(n):
            def pages():
                for i in range(3):
                    with lock:
                        live[0] += 1
                        peak[0] = max(peak[0], live[0])
                    time.sleep(.02)
                    with lock:
                        live[0] -= 1
                    yield n, i
            return pages
        got = list(util.ahead(self.ctx(), [source(n) for n in range(6)]))
        self.assertEqual(sorted(got), [(n, i) for n in range(6) for i in range(3)])
        self.assertGreater(peak[0], 1)
        one = types.SimpleNamespace(io=None)                      # без сети — по порядку, без потоков
        self.assertEqual(list(util.ahead(one, [source(0), source(1)])), [(n, i) for n in (0, 1) for i in range(3)])

    def test_error_and_stop_reach_collector(self):
        for err in (ValueError("x"), Stopped()):
            def bad():
                yield 1
                raise err

            def endless():
                while True:
                    time.sleep(.005)
                    yield 2
            before = threading.active_count()
            with self.assertRaises(type(err)):
                list(util.ahead(self.ctx(), [bad, endless]))
            self.assertEqual(threading.active_count(), before)    # лишние потоки не остались


class OrdersTest(DataTest):
    def test_pieces_cover_period(self):
        for days in (1, 3, 9, 30, 31, 365):
            a, b = "2026-01-01T00:00:00Z", (datetime(2026, 1, 1, 5) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
            p = orders._pieces(a, b)
            self.assertEqual((p[0][0], p[-1][1]), (a, b))
            self.assertTrue(all(x[1] == y[0] for x, y in zip(p, p[1:])))
            self.assertEqual(len(p) == 1, days <= 3, days)

    def test_buyer_price_stays_during_reload(self):
        """Повторный сбор заказов не стирает цену покупателя из отчёта ЛК ни на минуту."""
        self.add_shops(1)
        runner.run("M1", "products,postings,fbo_report", opener=MockOzon(), sleep=lambda s: None)
        q = "SELECT COUNT(*) n FROM hist_posting_item WHERE customer_price_source='fbo_report'"
        was, full = db.rows(q)[0]["n"], dump("hist_posting_item")
        self.assertGreater(was, 0)
        with mock.patch.object(fbo_report, "apply_to_orders", return_value=None):
            runner.run("M1", "postings", schedule="refresh", opener=MockOzon(), sleep=lambda s: None)
        self.assertEqual(db.rows(q)[0]["n"], was)
        self.assertEqual(dump("hist_posting_item"), full)


class HourlyTest(DataTest):
    def setUp(self):
        super().setUp()
        runner._owed.clear()
        self.add_shops(1)
        runner.run("M1", "all", opener=MockOzon(), sleep=lambda s: None)

    def hourly(self, what="all"):
        with mock.patch.object(mart, "_period", side_effect=mart._period) as p:
            r = runner.run("M1", what, schedule="refresh", opener=MockOzon(), sleep=lambda s: None)
        self.assertIn(r["status"], ("ok", "partial"))
        return [c.args[1:3] for c in p.call_args_list]

    def test_old_cancel_reaches_mart(self):
        """Отмену старше недели ежечасный сбор не видит, её приносит сбор за 30 дней — и в витрине меняется только этот день."""
        self.hourly()
        edge = (config.now_msk().date() - timedelta(days=int(config.settings()["history_days"]))).isoformat()
        r = db.rows("""SELECT * FROM hist_posting_item WHERE scheme='FBO' AND date_msk<? AND date_msk>=date(?,'-10 day')
                       AND status NOT LIKE 'cancelled%' ORDER BY date_msk DESC LIMIT 1""", (edge, edge))[0]
        good = dump("mart_daily_sku")
        # в базе — прошлое состояние: заказ отменён; Озон теперь отвечает, что он живой
        db.connect().execute("UPDATE hist_posting_item SET status='cancelled' WHERE posting_number=? AND sku=?",
                             (r["posting_number"], r["sku"]))
        mart.rebuild("M1", r["date_msk"], r["date_msk"])
        self.assertNotEqual(dump("mart_daily_sku"), good)
        self.hourly("postings")
        self.assertNotEqual(dump("mart_daily_sku"), good)
        # утренний сбор не прошёл: 30 дней загрузит ближайший ежечасный
        ads.mark_deep("M1", "postings_wide", config.iso(config.now_utc() - timedelta(hours=orders.WIDE_EVERY_H + 1)))
        spans = self.hourly("postings")
        self.assertTrue(orders.wide_recent("M1"))
        self.assertIn((r["date_msk"], r["date_msk"]), [s for s in spans if s[0] < edge])
        self.assertEqual(dump("mart_daily_sku"), good)

    def test_orders_period(self):
        """Ежечасно — неделя четырьмя кусками; полный сбор и сбор перед выгрузкой — 30 дней."""
        def asked(**kw):
            seen = set()
            with mock.patch.object(orders, "_pages", side_effect=lambda ctx, path, a, b: seen.add((a, b)) or iter(())):
                runner.run("M1", "postings", opener=MockOzon(), sleep=lambda s: None, **kw)
            days = (config.now_utc().date() - datetime.fromisoformat(min(seen)[0][:10]).date()).days
            return days, len(seen)
        self.assertEqual(asked(schedule="refresh"), (8, 4))
        self.assertEqual(asked(schedule="daily"), (31, 4))
        self.assertEqual(asked(trigger="export", extra={"export": True}), (31, 4))
        with mock.patch.object(orders, "_pages", side_effect=RuntimeError("обрыв")):       # неудача полного не считается
            ads.mark_deep("M1", "postings_wide", "2020-01-01T00:00:00Z")
            runner.run("M1", "postings", schedule="daily", opener=MockOzon(), sleep=lambda s: None)
        self.assertEqual(asked(schedule="refresh"), (31, 4))

    def test_changes_wait_for_next_mart(self):
        """Сбор без витрины (для «Цен», выгрузки или остановленный) не теряет изменившиеся дни: их досчитает следующий."""
        self.hourly()
        edge = (config.now_msk().date() - timedelta(days=int(config.settings()["history_days"]))).isoformat()
        r = db.rows("""SELECT * FROM hist_posting_item WHERE scheme='FBO' AND date_msk<? AND date_msk>=date(?,'-10 day')
                       AND status NOT LIKE 'cancelled%' ORDER BY date_msk DESC LIMIT 1""", (edge, edge))[0]
        good = dump("mart_daily_sku")
        db.connect().execute("UPDATE hist_posting_item SET status='cancelled' WHERE posting_number=? AND sku=?",
                             (r["posting_number"], r["sku"]))
        mart.rebuild("M1", r["date_msk"], r["date_msk"])
        bad = dump("mart_daily_sku")
        runner.run("M1", "postings", trigger="export", opener=MockOzon(), sleep=lambda s: None, extra={"export": True})
        self.assertEqual(dump("mart_daily_sku"), bad)              # заказ обновлён, витрина ещё нет
        self.hourly("postings")
        self.assertEqual(dump("mart_daily_sku"), good)
        self.assertFalse(runner._owed["M1"])

    def test_hour_equals_full_rebuild(self):
        """После ежечасного сбора витрина такая же, как если пересчитать её целиком."""
        self.hourly()
        self.hourly()
        got = dump("mart_daily_sku")
        mart.rebuild("M1", db.rows("SELECT MIN(date_msk) d FROM mart_daily_sku")[0]["d"])
        self.assertEqual(dump("mart_daily_sku"), got)

    def test_short_analytics_only_hourly(self):
        asked = []

        def run(schedule):
            asked.clear()
            m = MockOzon()

            def opener(req, timeout=None):
                if "/v1/analytics/data" in req.full_url:
                    import json
                    asked.append(json.loads(req.data)["date_from"])
                return m(req, timeout)
            shops.set_caps("M1", {"seller": True, "premium_pro": True, "ads": True})
            runner.run("M1", "analytics", schedule=schedule, opener=opener, sleep=lambda s: None)
            return (config.now_msk().date() - datetime.fromisoformat(min(asked)).date()).days
        self.assertEqual(run("refresh"), analytics.SHORT_DAYS)
        self.assertGreaterEqual(run("daily"), 13)

    def test_more_skips_events_only(self):
        with mock.patch.object(events, "rebuild") as ev, mock.patch.object(mart, "rebuild") as m:
            runner.run("M1", "all", schedule="prices", opener=MockOzon(), sleep=lambda s: None, extra={"more": True})
            self.assertEqual((ev.call_count, m.call_count), (0, 1))
            runner.run("M1", "all", schedule="prices", opener=MockOzon(), sleep=lambda s: None)
            self.assertEqual(ev.call_count, 1)

    def test_events_write_only_changes(self):
        def snap():
            return dump("events"), dump("event_windows")
        # события должны быть: сдвигаем цену в снимке
        db.connect().execute("""UPDATE snap_price SET marketing_seller_price=marketing_seller_price*0.5
                                WHERE slot=(SELECT MAX(slot) FROM snap_price)""")
        db.upsert("snap_price", [dict(r, slot="2026-01-01T00:00", snapshot_at="2026-01-01T00:00:00Z", marketing_seller_price=9999)
                                 for r in db.rows("SELECT * FROM snap_price LIMIT 3")])
        self.assertGreater(events.rebuild("M1"), 0)
        full = snap()
        saved = []
        real = db.upsert
        with mock.patch.object(db, "upsert", side_effect=lambda t, rows, c=None: (saved.append((t, len(rows))), real(t, rows, c))[1]):
            events.rebuild("M1")
        self.assertEqual(sum(n for t, n in saved if t == "events"), 0)
        self.assertEqual(snap(), full)
        c = db.connect()                               # испорченное и стёртое восстанавливается
        c.execute("UPDATE events SET title='x', detail='лишнее'")
        c.execute("DELETE FROM event_windows WHERE hours=(SELECT MIN(hours) FROM event_windows)")
        events.rebuild("M1")
        self.assertEqual(snap(), full)


class ScheduleTest(DataTest):
    def test_shops_together_and_events_once(self):
        self.add_shops(2)
        both, calls = threading.Barrier(2, timeout=5), []

        def fake(code, what, trigger, slot, schedule, extra=None):
            calls.append((code, schedule, bool((extra or {}).get("more"))))
            if schedule != "prices":
                both.wait()                            # дождутся друг друга, только если идут одновременно
            return {"status": "ok", "run_id": 1}
        t = datetime(2026, 12, 4, 6, 30, tzinfo=config.MSK)
        scheduler.tick(t, run=fake, spawn=scheduler._background)
        for x in scheduler._heavy:
            x.join(10)
        self.assertFalse(both.broken)
        self.assertEqual(sorted(calls), [("M1", "daily", False), ("M1", "prices", True), ("M2", "daily", False), ("M2", "prices", True)])
        scheduler.tick(t.replace(hour=6, minute=50), run=fake)
        self.assertEqual(len(calls), 4)                # слоты закрыты у обоих
        with mock.patch.object(scheduler, "_heavy_busy", return_value=True):
            scheduler.tick(t.replace(hour=7), run=fake)
        self.assertEqual(calls[4:], [("M1", "prices", False), ("M2", "prices", False)])   # долгий занят — журнал считает снимок


class SupplyTest(DataTest):
    """Сотни незакрытых заявок: каждый час не спрашивается то, что не изменилось."""
    N = 150

    def setUp(self):
        super().setUp()
        self.add_shops(1)
        self.oz = MockOzon()
        now = config.now_utc()
        at = lambda d: (now - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
        self.at = at
        self.oz.supply_orders = {i: supply_order(i, "COMPLETED", at(20), 154, 501, "ХОРУГВИНО_РФЦ", at(12), at(12), updated=at(10))
                                 for i in range(1, self.N + 1)}
        self.oz.supply_orders[900] = supply_order(900, "READY_TO_SUPPLY", at(1), 154, 501, "ХОРУГВИНО_РФЦ", at(-2), at(-2))
        self.oz.supply_bundles = {"b-%d-0" % i: [{"sku": 9001, "offer_id": "A", "quantity": 10}] for i in self.oz.supply_orders}
        self.oz.supply_acts = {}

    def go(self, schedule="refresh"):
        self.oz.bodies.clear()
        r = runner.run("M1", "supply_orders", schedule=schedule, opener=self.oz, sleep=lambda s: None)
        self.assertEqual(r["status"], "ok", r["summary"])
        return ([b["bundle_ids"][0] for p, b in self.oz.bodies if p == "/v1/supply-order/bundle"],
                [b["supply_id"] for p, b in self.oz.bodies if p == "/v1/supply-order/act/product/get"])

    def act(self, sid, q):
        self.oz.supply_acts[sid] = [{"act_id": 1, "type": "ACCEPTANCE", "items": [
            {"sku_info": {"sku": 9001, "offer_id": "A"}, "declared_quantity": 10, "fact_quantity": q}]}]

    def test_hour_asks_little_and_reaches_everyone(self):
        bundles, acts = self.go()
        self.assertEqual((len(bundles), len(acts)), (self.N + 1, supply_col.ACTS_SHORT))
        full, asked = dump("hist_supply_order_item"), set(acts)
        self.act(20, 9)                                                  # акт появился у одной из старых
        for _ in range(4):
            bundles, acts = self.go()
            self.assertEqual(bundles, ["b-900-0"])                       # неотгруженную могли изменить
            self.assertLessEqual(len(acts), supply_col.ACTS_SHORT)
            self.assertFalse(asked & set(acts))
            asked |= set(acts)
        self.assertEqual(len(asked), self.N)                             # очередь дошла до всех
        self.assertEqual(self.go(), (["b-900-0"], []))                   # и сегодня больше никого не спрашиваем
        o = db.rows("SELECT qty_accepted, is_closed, qty_declared FROM hist_supply_order WHERE order_id=2")[0]
        self.assertEqual(tuple(o.values()), (9, 1, 10))
        self.assertEqual([x[:4] for x in dump("hist_supply_order_item")], [x[:4] for x in full])

    def test_status_change_reads_again(self):
        self.go()
        self.oz.supply_bundles["b-900-0"] = [{"sku": 9001, "offer_id": "A", "quantity": 7}]
        self.oz.supply_orders[900].update(state="IN_TRANSIT", state_updated_date=self.at(0))
        self.assertEqual(self.go()[0], ["b-900-0"])                      # уехала — состав прочитан последний раз
        self.assertEqual(self.go()[0], [])
        self.assertEqual(db.rows("SELECT qty_declared q FROM hist_supply_order WHERE order_id=900")[0]["q"], 7)
        # приняли: акт ждём каждый час, а известное «принято» не стирается, когда акт не спрашивали или был 429
        self.oz.supply_orders[900].update(state="REPORTS_CONFIRMATION_AWAITING", state_updated_date=self.at(0))
        for _ in range(6):
            self.go()
        self.assertIn(9000, self.go()[1])
        self.act(9000, 6)
        self.go()
        for fail in (True, False):
            if fail:
                self.oz.fail["/v1/supply-order/act/product/get"] = 429
            self.go()
            self.oz.fail.clear()
            o = db.rows("SELECT qty_accepted, is_closed FROM hist_supply_order WHERE order_id=900")[0]
            self.assertEqual(tuple(o.values()), (6, 0))
