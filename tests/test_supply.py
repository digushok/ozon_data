"""Заявки на поставку FBO: сбор (только чтение), смены статусов, состав, принято, витрина «едет» и срок поставки."""
from datetime import date, timedelta

from tests.base import DataTest
from ozondata import db, runner, supply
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

    def test_read_only(self):
        """Сборщик ничего не создаёт и не меняет в Озоне: только методы чтения."""
        self.run_()
        used = {p for p, _ in self.oz.bodies if "supply" in p}
        self.assertEqual(used, {"/v3/supply-order/list", "/v3/supply-order/get", "/v1/supply-order/bundle",
                                "/v1/supply-order/act/product/get"})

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
