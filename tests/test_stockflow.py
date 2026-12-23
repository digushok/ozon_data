"""Движение остатков: журнал ответов из сырых файлов, «вернулось», отмены, поставки, запаздывание, Excel."""
import gzip
import json
import os
import zipfile
from datetime import timedelta

from tests.base import DataTest
from ozondata import config, db, runner, stockflow as SF
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731


class FlowTest(DataTest):
    def setUp(self):
        super().setUp()
        self.add_shops(1)
        self.t = config.now_utc().replace(hour=4, minute=6, second=0, microsecond=0) - timedelta(days=1)
        db.upsert("sku_groups", [{"shop": "M1", "sku": s, "offer_id": "a%d" % s, "group_key": "7сд", "group_name": "7сд",
                                  "source": "manual"} for s in (1, 2)])
        self.n = 0

    def at(self, hours):
        return config.iso(self.t + timedelta(hours=hours))

    def stock(self, hours, valid=0, **left):
        """Ответ Озона об остатках: s1=…, s2=…; остаток SKU разложен по двум складам."""
        self.n += 1
        rel = "M1/seller/v1_analytics_stocks/%d.json.gz" % self.n
        path = os.path.join(config.RAW_DIR, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        items = [{"sku": int(k[1:]), "available_stock_count": x, "valid_stock_count": valid if w == 1 else 0}
                 for k, v in left.items() for w, x in ((1, v // 2), (2, v - v // 2))]
        with gzip.open(path, "wt", encoding="utf-8") as f:
            json.dump({"at": self.at(hours), "response": {"items": items}}, f)
        db.insert("raw_responses", {"shop": "M1", "api": "seller", "method": SF.METHOD, "http_status": 200, "file": rel,
                                    "collected_at": self.at(hours)})

    def order(self, hours, sku=1, qty=1, status="delivering"):
        self.n += 1
        db.upsert("hist_posting_item", [{"shop": "M1", "scheme": "FBO", "posting_number": "p%d" % self.n, "sku": sku,
                                         "created_at": self.at(hours), "date_msk": self.at(hours)[:10], "status": status,
                                         "quantity": qty}])

    def sheet(self, name):
        return next(rows for n, _h, rows in SF.report("7сд")["sheets"] if n == name)

    def total(self):
        rows = self.sheet("По снимкам")
        self.assertEqual(len(rows), 1)
        return dict(zip(SF.HEAD, rows[0]))

    def test_example_of_owner(self):
        """23.12, 07:06–15:56: было 1 347, продали 188, осталось 1 257 → вернулось 98; границы — по времени ответов."""
        self.stock(0, s1=1000, s2=347)
        self.stock(8 + 50 / 60, s1=930, s2=327)
        self.order(1, 1, 150)
        self.order(5, 2, 38)
        self.order(-.1, 1, 9)
        self.order(8.9, 1, 9)
        r = self.total()
        self.assertEqual((r["Остаток в начале"], r["Продано"], r["Остаток в конце"], r["Вернулось"]), (1347, 188, 1257, 98))
        self.assertEqual((r["Начало (МСК)"][-5:], r["Конец (МСК)"][-5:]), ("07:06", "15:56"))

    def test_cancelled_not_counted_twice(self):
        self.stock(0, s1=100)
        self.stock(5, s1=90)
        self.order(1, 1, 10)
        self.order(2, 1, 7, "cancelled")        # заказан и отменён внутри промежутка — остаток не изменил
        r = self.total()
        self.assertEqual((r["Продано"], r["Заказано и уже отменено"], r["Вернулось"]), (10, 7, 0))

    def test_supply_is_not_return(self):
        self.stock(0, s1=100)
        self.stock(10, s1=190)
        self.order(1, 1, 15)
        db.upsert("hist_supply_order", [{"shop": "M1", "order_id": 5, "supply_id": 1, "accepted_at": self.at(3)}])
        db.upsert("hist_supply_order_item", [{"shop": "M1", "order_id": 5, "supply_id": 1, "sku": 1, "qty_declared": 101,
                                              "qty_accepted": 100}])
        r = self.total()
        self.assertEqual((r["Поступило по поставкам"], r["Вернулось"]), (100, 5))
        self.assertEqual(self.sheet("Поставки")[0][4], 100)

    def test_lag_seen_on_shift(self):
        """Озон отстаёт на час: «вернулось» 5 шт, а при заказах, сдвинутых на час, — ноль."""
        self.stock(0, s1=100)
        self.stock(10, s1=90)
        for h in range(1, 10):
            self.order(h - .5, 1, 1)
        self.order(-.5, 1, 1)
        self.order(9.5, 1, 6)
        r = self.sheet("Запаздывание")[-1]
        self.assertEqual((r[1], r[1 + SF.LAGS.index(60)]), (5, 0))

    def test_valid_and_returns_shown(self):
        self.stock(0, valid=40, s1=100)
        self.stock(6, valid=10, s1=130)
        db.upsert("hist_return", [{"shop": "M1", "return_id": 1, "schema": "FBO", "type": "Cancellation", "sku": 1,
                                   "quantity": 4, "final_moment": self.at(2)}])
        r = self.total()
        self.assertEqual((r["Вернулось"], r["Готовится к продаже: изменение"], r["Возвраты Озона, прибывшие на склад"]),
                         (30, -30, 4))

    def test_days_and_missing_sku(self):
        self.stock(-24, s1=100, s2=50)
        self.stock(-20, s1=95)                  # о втором Озон промолчал
        self.stock(0, s1=80, s2=40)
        self.stock(6, s1=70, s2=40)
        self.assertEqual([(r[3], r[6]) for r in self.sheet("По дням")], [(150, 120), (120, 110)])
        self.assertEqual(SF.sync("M1"), 0)      # второй раз ничего не дописывает

    def test_collected_by_run_and_xlsx(self):
        runner.run("M1", "products,stocks", opener=MockOzon(), sleep=NOSLEEP)
        n = db.rows("SELECT SUM(available) n FROM stock_log")[0]["n"]
        self.assertTrue(n)
        self.assertEqual(n, db.rows("SELECT SUM(available) n FROM snap_stock_cluster")[0]["n"])
        self.stock(0, s1=5)
        self.stock(6, s1=5)
        path = SF.make_xlsx("7сд")
        self.assertIsNone(zipfile.ZipFile(path).testzip())
        os.remove(path)
        with self.assertRaises(ValueError):
            SF.make_xlsx("нет такой")
