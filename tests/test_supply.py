"""Заявки на поставку FBO: сбор (только чтение), смены статусов, состав, принято, витрина «едет» и срок поставки."""
from datetime import date, timedelta

from tests.base import DataTest
from ozondata import db, progress, runner, supply
from ozondata.mock import MockOzon, supply_order

NOSLEEP = lambda s: None  # noqa: E731
T = date.today()


def iso(d, h=10):
    return "%sT%02d:00:00Z" % (d.isoformat(), h)


class SupplyTest(DataTest):
    def setUp(self):
        super().setUp()
        self.add_shops(1)
        self.oz = MockOzon()
        self.oz.supply_orders = {
            # в пути, таймслот через 3 дня — на склад кластера 154
            1: supply_order(1, "IN_TRANSIT", iso(T - timedelta(days=4)), 154, 501, "ХОРУГВИНО_РФЦ",
                            iso(T + timedelta(days=3), 9), iso(T + timedelta(days=3), 10)),
            # принята: создана 30 дней назад, приёмка 20 дней назад → срок 10 дней
            2: supply_order(2, "COMPLETED", iso(T - timedelta(days=30)), 154, 501, "ХОРУГВИНО_РФЦ",
                            iso(T - timedelta(days=22), 9), iso(T - timedelta(days=22), 10),
                            updated=iso(T - timedelta(days=20))),
            # отменена — в «едет» не попадает
            3: supply_order(3, "CANCELLED", iso(T - timedelta(days=5)), 200, 600, "КАЗАНЬ_РФЦ"),
        }
        self.oz.supply_bundles = {
            "b-1-0": [{"sku": 9001, "offer_id": "SD64-B1", "quantity": 40}, {"sku": 9003, "offer_id": "USB32-A",
                                                                             "quantity": 20}],
            "b-2-0": [{"sku": 9001, "offer_id": "SD64-B1", "quantity": 30}],
            "b-3-0": [{"sku": 9001, "offer_id": "SD64-B1", "quantity": 5}]}
        self.oz.supply_acts = {20: [{"act_id": 7, "type": "ACCEPTANCE", "items": [
            {"sku_info": {"sku": 9001, "offer_id": "SD64-B1"}, "declared_quantity": 30, "fact_quantity": 29}]}]}
        db.upsert("snap_stock_cluster", [{"shop": "M1", "date_msk": T.isoformat(), "sku": 9001, "cluster_id": 154,
                                          "warehouse_id": 501, "cluster_name": "Москва, МО и Дальние регионы"}])

    def run_(self):
        rep = runner.run("M1", "supply_orders", opener=self.oz, sleep=NOSLEEP)
        st = {x["collector"]: x for x in rep["items"]}["supply_orders"]
        self.assertEqual(st["status"], "ok", rep["summary"])
        return rep

    def test_in_transit_eta_and_lead_time(self):
        self.run_()
        o = {r["order_id"]: r for r in db.rows("SELECT * FROM hist_supply_order WHERE shop='M1'")}
        self.assertEqual(set(o), {1, 2, 3})
        self.assertEqual((o[1]["state"], o[1]["cluster_id"], o[1]["storage_warehouse_name"]),
                         ("IN_TRANSIT", 154, "ХОРУГВИНО_РФЦ"))
        self.assertEqual(o[1]["eta_date"], (T + timedelta(days=3)).isoformat())
        self.assertEqual((o[1]["items_count"], o[1]["qty_declared"]), (2, 60))
        self.assertEqual((o[2]["accepted_date"], o[2]["qty_accepted"], o[2]["is_closed"]),
                         ((T - timedelta(days=20)).isoformat(), 29, 1))
        it = {(r["order_id"], r["sku"]): r for r in db.rows("SELECT * FROM hist_supply_order_item")}
        self.assertEqual((it[(2, 9001)]["qty_declared"], it[(2, 9001)]["qty_accepted"]), (30, 29))
        self.assertIsNone(it[(1, 9001)]["qty_accepted"])                # ещё не принята
        # витрина: что едет по SKU и кластеру и когда
        eta = {(r["sku"], r["cluster_id"]): r for r in db.rows("SELECT * FROM mart_supply_eta WHERE shop='M1'")}
        self.assertEqual(set(eta), {(9001, 154), (9003, 154)})            # отменённая и принятая не едут
        r = eta[(9001, 154)]
        self.assertEqual((r["qty"], r["eta_date"], r["stage"], r["cluster_name"]),
                         (40, (T + timedelta(days=3)).isoformat(), "в пути", "Москва, МО и Дальние регионы"))
        # фактический срок поставки по кластеру за 60 дней
        lt = {r["cluster_id"]: r for r in db.rows("SELECT * FROM supply_lead_time WHERE shop='M1'")}
        self.assertEqual((lt[154]["orders"], lt[154]["median_days"]), (1, 10.0))
        self.assertEqual(supply.view("M1")["lead_time"][0]["median_days"], 10.0)

    def test_status_history_and_closed_untouched(self):
        self.run_()
        # заявка 1 приехала: статус сменился — история из двух записей, дата приёмки — по смене статуса
        self.oz.supply_orders[1]["state"] = "ACCEPTANCE_AT_STORAGE_WAREHOUSE"
        self.oz.supply_orders[1]["state_updated_date"] = iso(T, 8)
        self.oz.bodies.clear()
        self.run_()
        h = db.rows("SELECT state, state_updated_at FROM hist_supply_order_state WHERE order_id=1 ORDER BY state_updated_at")
        self.assertEqual([x["state"] for x in h], ["IN_TRANSIT", "ACCEPTANCE_AT_STORAGE_WAREHOUSE"])
        o = db.rows("SELECT * FROM hist_supply_order WHERE order_id=1")[0]
        self.assertEqual((o["accepted_date"], o["accepted_source"]), (T.isoformat(), "state_acceptance"))
        eta = db.rows("SELECT stage FROM mart_supply_eta WHERE sku=9001")
        self.assertEqual([x["stage"] for x in eta], ["приёмка"])
        # закрытые (2 — принята, 3 — отменена) повторно не запрашиваются
        got = [i for p, b in self.oz.bodies if p == "/v3/supply-order/get" for i in b["order_ids"]]
        self.assertEqual(got, ["1"])
        n = len(db.rows("SELECT 1 FROM hist_supply_order_item"))
        self.run_()                                                       # повтор — без дублей
        self.assertEqual(len(db.rows("SELECT 1 FROM hist_supply_order_item")), n)
        self.assertEqual(len(db.rows("SELECT 1 FROM hist_supply_order_state WHERE order_id=1")), 2)

    def test_empty_act_not_zero(self):
        """Акт приёмки ещё пустой — «принято» неизвестно (не 0), заявка не закрыта; акт пришёл — записан и закрыта.
        Старая запись «принято 0» (до 1.16.1) перепроверяется."""
        acts = self.oz.supply_acts
        self.oz.supply_acts = {}
        self.run_()
        o = db.rows("SELECT * FROM hist_supply_order WHERE order_id=2")[0]
        self.assertEqual((o["qty_accepted"], o["is_closed"]), (None, 0))
        self.assertIsNone(db.rows("SELECT qty_accepted FROM hist_supply_order_item WHERE order_id=2")[0]["qty_accepted"])
        self.oz.supply_acts = acts
        self.run_()
        o = db.rows("SELECT * FROM hist_supply_order WHERE order_id=2")[0]
        self.assertEqual((o["qty_accepted"], o["is_closed"]), (29, 1))
        # как писала 1.16.0: принято 0 и закрыта — при следующем сборе запрашивается снова
        c = db.connect()
        c.execute("UPDATE hist_supply_order SET qty_accepted=0 WHERE order_id=2")
        c.execute("UPDATE hist_supply_order_item SET qty_accepted=0 WHERE order_id=2")
        c.commit()
        self.oz.bodies.clear()
        self.run_()
        got = [i for p, b in self.oz.bodies if p == "/v3/supply-order/get" for i in b["order_ids"]]
        self.assertIn("2", got)
        self.assertEqual(db.rows("SELECT qty_accepted FROM hist_supply_order WHERE order_id=2")[0]["qty_accepted"], 29)

    def test_act_error_does_not_stop(self):
        """Ошибка акта (лимит запросов) — заявка сохраняется без «принято», не закрыта, остальные собраны."""
        self.oz.fail["/v1/supply-order/act/product/get"] = 429
        self.run_()
        o = {r["order_id"]: r for r in db.rows("SELECT * FROM hist_supply_order WHERE shop='M1'")}
        self.assertEqual(set(o), {1, 2, 3})
        self.assertEqual((o[2]["qty_accepted"], o[2]["is_closed"]), (None, 0))
        del self.oz.fail["/v1/supply-order/act/product/get"]
        self.run_()
        self.assertEqual(db.rows("SELECT qty_accepted FROM hist_supply_order WHERE order_id=2")[0]["qty_accepted"], 29)

    def test_act_limit_pauses_acts_and_old_acts_given_up(self):
        """1.21.1: на «слишком часто» (429) остальные акты — в следующем сборе; акта нет 30+ дней после завершения —
        заявка закрывается с «принято» неизвестно и больше не запрашивается."""
        o2 = self.oz.supply_orders[2]
        self.oz.supply_orders[4] = dict(o2, order_id=4, order_number="2000000004",
                                        supplies=[dict(o2["supplies"][0], supply_id=40, bundle_id="b-2-0")])
        self.oz.fail["/v1/supply-order/act/product/get"] = 429
        self.run_()
        asked = [b for p, b in self.oz.bodies if p == "/v1/supply-order/act/product/get"]
        self.assertEqual(len({b["supply_id"] for b in asked}), 1)              # после первого отказа — не спрашиваем
        del self.oz.fail["/v1/supply-order/act/product/get"]
        self.oz.supply_acts = {}
        old = iso(T - timedelta(days=45))
        for k in (2, 4):
            self.oz.supply_orders[k] = dict(self.oz.supply_orders[k], state_updated_date=old)
        self.run_()
        o = {r["order_id"]: r for r in db.rows("SELECT * FROM hist_supply_order WHERE shop='M1'")}
        self.assertEqual({(o[k]["qty_accepted"], o[k]["is_closed"]) for k in (2, 4)}, {(None, 1)})
        self.oz.bodies.clear()
        self.run_()
        self.assertFalse([b for p, b in self.oz.bodies if p == "/v1/supply-order/act/product/get"])

    def test_read_only(self):
        """Сборщик ничего не создаёт и не меняет в Озоне: только методы чтения."""
        self.run_()
        used = {p for p, _ in self.oz.bodies if "supply" in p}
        self.assertEqual(used, {"/v3/supply-order/list", "/v3/supply-order/get", "/v1/supply-order/bundle",
                                "/v1/supply-order/act/product/get"})

    def hourly(self):
        self.oz.bodies.clear()
        r = runner.run("M1", "supply_orders", schedule="refresh", opener=self.oz, sleep=NOSLEEP)
        self.assertEqual(r["status"], "ok", r["summary"])
        return self.oz.bodies

    def test_hourly_skips_archive_and_checks_transitions(self):
        self.assertIn("COMPLETED", self.hourly()[0][1]["filter"]["states"])  # первая загрузка полная
        calls = self.hourly()
        self.assertNotIn("COMPLETED", calls[0][1]["filter"]["states"])
        self.assertEqual([p for p, _ in calls], ["/v3/supply-order/list", "/v3/supply-order/get"])
        self.assertEqual(calls[-1][1]["order_ids"], ["1"])
        self.assertEqual(db.rows("SELECT qty_declared FROM hist_supply_order WHERE order_id=1")[0]["qty_declared"], 60)
        self.oz.supply_orders[1]["state"] = "COMPLETED"
        self.oz.supply_acts[10] = self.oz.supply_acts[20]
        self.oz.supply_orders[4] = supply_order(4, "DATA_FILLING", iso(T), 154, 501, "Склад")
        self.hourly()
        self.assertEqual(list(db.tuples("SELECT state,qty_accepted,is_closed FROM hist_supply_order WHERE order_id=1")),
                         [("COMPLETED", 29, 1)])
        self.assertEqual(self.hourly()[1][1]["order_ids"], ["4"])

    def test_hourly_bundle_change_and_missing_items(self):
        self.run_()
        self.oz.supply_bundles["new"] = [{"sku": 9002, "quantity": 17}]
        self.oz.supply_orders[1]["supplies"][0]["bundle_id"] = "new"
        for _ in range(2):
            self.assertIn("/v1/supply-order/bundle", [p for p, _ in self.hourly()])
            self.assertEqual(list(db.tuples("SELECT sku,qty_declared FROM hist_supply_order_item WHERE order_id=1")),
                             [(9002, 17)])
            db.connect().execute("DELETE FROM hist_supply_order_item WHERE order_id=1")

    def test_429_only_once_and_retry_next_hour(self):
        self.oz.fail["/v1/supply-order/act/product/get"] = 429
        self.run_()
        self.assertEqual(self.oz.calls.count("/v1/supply-order/act/product/get"), 1)
        del self.oz.fail["/v1/supply-order/act/product/get"]
        self.assertIn("/v1/supply-order/act/product/get", [p for p, _ in self.hourly()])
        self.assertEqual(list(db.tuples("SELECT qty_accepted FROM hist_supply_order WHERE order_id=2")), [(29,)])

    def test_partial_act_does_not_close_order(self):
        self.oz.supply_orders[2]["supplies"].append({"supply_id": 21, "bundle_id": "b-1-0"})
        self.run_()
        self.assertEqual(list(db.tuples("SELECT DISTINCT is_closed FROM hist_supply_order WHERE order_id=2")), [(0,)])
        self.oz.supply_acts[21] = self.oz.supply_acts[20]
        self.oz.bodies.clear()
        self.run_()
        self.assertEqual([b["supply_id"] for p, b in self.oz.bodies if p.endswith("/act/product/get")], [21])
        self.assertEqual(list(db.tuples("SELECT DISTINCT is_closed FROM hist_supply_order WHERE order_id=2")), [(1,)])

    def test_accepted_before_completion_needs_final_act(self):
        order = self.oz.supply_orders[2]
        order["state"] = "REPORTS_CONFIRMATION_AWAITING"
        self.run_()
        order["state"] = "COMPLETED"
        self.oz.fail["/v1/supply-order/act/product/get"] = 429
        self.hourly()
        read = "SELECT qty_accepted, is_closed FROM hist_supply_order WHERE order_id=2"
        self.assertEqual(list(db.tuples(read)), [(29, 0)])
        self.oz.fail.clear()
        self.oz.supply_acts[20][0]["items"][0]["fact_quantity"] = 30
        self.hourly()
        self.assertEqual(list(db.tuples(read)), [(30, 1)])

    def test_old_empty_act_waits_for_next_check(self):
        self.oz.supply_acts = {}
        self.run_()
        self.assertEqual(self.hourly()[1][1]["order_ids"], ["1"])
        db.connect().execute("UPDATE hist_supply_order SET act_checked_at=? WHERE order_id=2",
                             (iso(T - timedelta(days=2)),))
        self.assertIn("/v1/supply-order/act/product/get", [p for p, _ in self.hourly()])

    def test_supply_progress(self):
        details = []

        def opener(req, timeout=None):
            details.extend(p["detail"] for p in progress.snapshot().values())
            return self.oz(req, timeout)
        runner.run("M1", "supply_orders", opener=opener, sleep=NOSLEEP)
        self.assertTrue(any("Заявка 2 из 3" in d and "акт" in d for d in details), details)

    def test_repeated_cursor_fails_without_replacing_items(self):
        self.run_()
        before = list(db.tuples("SELECT * FROM hist_supply_order_item"))
        self.oz.supply_orders[1]["supplies"][0]["bundle_id"] = "changed"
        self.oz._v1_supply_order_bundle = lambda *args: {"has_next": True, "last_id": "x", "items": []}
        result = runner.run("M1", "supply_orders", opener=self.oz, sleep=NOSLEEP)
        self.assertEqual(result["status"], "error")
        self.assertEqual(before, list(db.tuples("SELECT * FROM hist_supply_order_item")))

    def test_probe_chain(self):
        """Проверка доступа проходит цепочкой: список → заявка → состав → акт (по первой заявке)."""
        from ozondata import probe, shops
        res = probe.run(shops.get("M1"), opener=self.oz)
        st = {r["method"]: r["status"] for r in res["results"] if "supply" in r["method"]}
        self.assertEqual(st, {"/v3/supply-order/list": "ok", "/v3/supply-order/get": "ok",
                              "/v1/supply-order/bundle": "ok", "/v1/supply-order/act/product/get": "ok"})

    def test_api(self):
        from ozondata import server
        self.run_()
        d = server.api_supply({"shop": "M1"})
        self.assertEqual({(r["sku"], r["qty"]) for r in d["eta"]}, {(9001, 40), (9003, 20)})


class ArrivalTest(DataTest):
    """Когда началась «приёмка на складе» и когда на складе назначения доступный остаток вырос на привезённое."""

    def setUp(self):
        super().setUp()
        self.add_shops(1)
        self.oz = MockOzon()
        d = lambda n: T - timedelta(days=n)  # noqa: E731
        # приёмка началась 3 дня назад в 08:00 UTC; в заявке 40 шт 9001 и 20 шт 9003 на склад 501
        self.oz.supply_orders = {1: supply_order(1, "ACCEPTANCE_AT_STORAGE_WAREHOUSE", iso(d(6)), 154, 501,
                                                 "ХОРУГВИНО_РФЦ", iso(d(3), 7), iso(d(3), 8), updated=iso(d(3), 8))}
        self.oz.supply_bundles = {"b-1-0": [{"sku": 9001, "offer_id": "SD64-B1", "quantity": 40},
                                            {"sku": 9003, "offer_id": "USB32-A", "quantity": 20}]}
        snap = []
        # доступно на складе 501: 10 → 8 (снимок до начала приёмки) → 20 → 45; на другом складе — шум
        for n, av in ((4, 10), (3, 8), (2, 20), (1, 45)):
            snap.append({"shop": "M1", "date_msk": d(n).isoformat(), "snapshot_at": iso(d(n), 6), "sku": 9001,
                         "cluster_id": 154, "warehouse_id": 501, "available": av, "valid": 0})
            snap.append({"shop": "M1", "date_msk": d(n).isoformat(), "snapshot_at": iso(d(n), 6), "sku": 9001,
                         "cluster_id": 200, "warehouse_id": 600, "available": 500 + n, "valid": 0})
        db.upsert("snap_stock_cluster", snap)
        # продажи со склада 501 после снимка «до»: 3 шт (их надо прибавить к росту); со склада 600 и отменённые — нет
        post = [("P1", 501, "delivered", 3, iso(d(2), 10)), ("P2", 600, "delivered", 100, iso(d(2), 10)),
                ("P3", 501, "cancelled", 50, iso(d(2), 11))]
        db.upsert("hist_posting", [{"shop": "M1", "posting_number": p, "scheme": "FBO", "warehouse_id": w,
                                    "status": s, "created_at": at, "in_process_at": at, "date_msk": at[:10]}
                                   for p, w, s, q, at in post])
        db.upsert("hist_posting_item", [{"shop": "M1", "posting_number": p, "scheme": "FBO", "sku": 9001,
                                         "status": s, "quantity": q, "created_at": at, "date_msk": at[:10]}
                                        for p, w, s, q, at in post])

    def test_acceptance_start_and_stock_up(self):
        rep = runner.run("M1", "supply_orders", opener=self.oz, sleep=NOSLEEP)
        self.assertEqual({x["collector"]: x for x in rep["items"]}["supply_orders"]["status"], "ok", rep["summary"])
        a = {r["sku"]: r for r in db.rows("SELECT * FROM supply_arrival WHERE shop='M1'")}
        r = a[9001]
        self.assertEqual((r["acceptance_started_at"], r["acceptance_started_source"], r["storage_warehouse_id"]),
                         (iso(T - timedelta(days=3), 8), "ozon_state_time", 501))
        self.assertEqual((r["qty_expected"], r["stock_before"], r["stock_before_date"]),
                         (40, 8, (T - timedelta(days=3)).isoformat()))
        self.assertEqual(r["first_rise_date"], (T - timedelta(days=2)).isoformat())   # 20 − 8 = +12
        self.assertEqual(r["stocked_date"], (T - timedelta(days=1)).isoformat())      # 45 − 8 + 3 продано = 40
        self.assertEqual((r["stock_rise"], r["sold_since"], r["days_to_stock"], r["status"]),
                         (40, 3, 2, "в продаже"))
        # 9003 на складе так и не появился
        x = a[9003]
        self.assertEqual((x["stock_before"], x["first_rise_date"], x["stocked_date"], x["status"]),
                         (0, None, None, "приёмка, остаток не вырос"))
        # срок «приёмка → в продаже» в сводке по кластерам и в /api/supply
        from ozondata import server
        d = server.api_supply({"shop": "M1"})
        self.assertEqual({(r["sku"], r["days_to_stock"]) for r in d["arrival"]}, {(9001, 2), (9003, None)})
        lt = {r["cluster_id"]: r for r in d["lead_time"]}
        self.assertEqual((lt[154]["stock_supplies"], lt[154]["stock_median_days"]), (1, 2.0))

    def test_crossdock_without_storage_warehouse_by_cluster(self):
        """Кросс-докинг: Озон не даёт склад хранения (только кластер) — рост остатка по всему кластеру поставки."""
        T3 = T - timedelta(days=3)
        # кластер размещения 4039 (ID из заявок) ≠ ID кластера в снимке остатков (154): связь — /v1/cluster/list
        self.oz.supply_orders = {1: supply_order(1, "ACCEPTANCE_AT_STORAGE_WAREHOUSE", iso(T - timedelta(days=6)), 4039,
                                                 None, None, iso(T3, 7), iso(T3, 8), updated=iso(T3, 8))}
        runner.run("M1", "supply_orders", opener=self.oz, sleep=NOSLEEP)
        self.assertEqual(db.rows("SELECT cluster_id, warehouse_ids FROM dim_cluster WHERE macrolocal_cluster_id=4039")[0],
                         {"cluster_id": 154, "warehouse_ids": "501"})
        self.assertEqual(db.rows("SELECT cluster_name FROM hist_supply_order")[0]["cluster_name"],
                         "Москва, МО и Дальние регионы")
        a = {r["sku"]: r for r in db.rows("SELECT * FROM supply_arrival WHERE shop='M1'")}
        r = a[9001]
        self.assertIsNone(r["storage_warehouse_id"])
        self.assertEqual((r["stock_before"], r["first_rise_date"], r["stocked_date"], r["sold_since"], r["status"]),
                         (8, (T - timedelta(days=2)).isoformat(), (T - timedelta(days=1)).isoformat(), 3, "в продаже"))
        self.assertEqual(a[9003]["status"], "приёмка, остаток не вырос")

    def test_no_snapshot_before(self):
        db.connect().execute("DELETE FROM snap_stock_cluster WHERE date_msk < ?",
                             ((T - timedelta(days=2)).isoformat(),))
        runner.run("M1", "supply_orders", opener=self.oz, sleep=NOSLEEP)
        r = db.rows("SELECT * FROM supply_arrival WHERE sku=9001")[0]
        self.assertEqual((r["stock_before"], r["stocked_date"], r["status"]), (None, None, "нет снимка остатков до приёмки"))
