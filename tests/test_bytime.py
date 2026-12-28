"""Выгрузка «По часам и минутам»: границы, шаг, нули и пустоты, остаток, цены, реклама, список заказов, файлы."""
import csv
import os
import zipfile
from datetime import datetime, timedelta
from unittest import mock

from tests.base import DataTest
from ozondata import bytime as BT, config, db, export, server

NOW = datetime(2026, 12, 20, 18, 30, tzinfo=config.MSK)


class ByTimeTest(DataTest):
    def setUp(self):
        super().setUp()
        self.add_shops(1)
        for name, v in (("now_utc", NOW), ("now_msk", NOW)):
            p = mock.patch.object(config, name, lambda v=v: v)
            p.start()
            self.addCleanup(p.stop)
        db.upsert("sku_groups", [{"shop": "M1", "sku": s, "offer_id": "a%d" % s, "group_key": g, "group_name": g,
                                  "source": "manual"} for s, g in ((1, "7сд"), (2, "7сд"), (3, "pb"))])
        self.n = 0
        self.order("2026-12-01 12:00")          # история в базе — с 1 декабря
        self.collected("2026-12-20 18:10")

    @staticmethod
    def utc(msk):
        return config.iso(datetime.fromisoformat(msk).replace(tzinfo=config.MSK))

    def collected(self, msk):
        db.upsert("run_methods", [{"run_id": 1, "shop": "M1", "collector": "postings", "status": "ok", "started_at": self.utc(msk)}])

    def order(self, msk, sku=1, qty=1, price=1000, paid=None, status="delivering", posting=None, scheme="FBO"):
        self.n += 1
        p = posting or "p%d" % self.n
        row = {"shop": "M1", "scheme": scheme, "posting_number": p, "created_at": self.utc(msk), "date_msk": msk[:10],
               "status": status}
        db.upsert("hist_posting", [dict(row, city="Тверь")])
        db.upsert("hist_posting_item", [dict(row, sku=sku, quantity=qty, price=price, customer_price=paid, name="Карта %d" % sku)])

    def run_(self, a, b, step=60, by="shop", blocks=("orders",), **kw):
        r = BT.build(dict({"from": a, "to": b, "step": step, "by": by, "blocks": list(blocks)}, **kw))
        self.notes = r["notes"]
        return [dict(zip(r["head"], x)) for x in r["rows"]]

    def test_minutes_and_bounds(self):
        self.order("2026-12-19 09:59")
        self.order("2026-12-19 10:00", qty=2)
        self.order("2026-12-19 10:04:59", status="cancelled")
        self.order("2026-12-19 10:05")
        self.order("2026-12-19 10:10")          # «до» не входит
        r = self.run_("2026-12-19T10:00", "2026-12-19T10:10", 5)
        self.assertEqual([(x["С (МСК)"], x["До (МСК)"], x["Заказов"], x["Заказано, шт"], x["Из них отменено на сейчас, шт"])
                          for x in r], [("10:00", "10:05", 2, 3, 1), ("10:05", "10:10", 1, 1, 0)])
        self.assertEqual(len(self.run_("2026-12-19T10:00", "2026-12-19T10:10", 1)), 10)

    def test_uneven_bounds_and_moscow_midnight(self):
        self.order("2026-12-19 00:30")          # по UTC — ещё 18-е
        r = self.run_("2026-12-18T22:20", "2026-12-19T01:10")
        self.assertEqual([(x["Дата"], x["С (МСК)"], x["До (МСК)"], x["Заказов"]) for x in r],
                         [("2026-12-18", "22:20", "23:00", 0), ("2026-12-18", "23:00", "24:00", 0),
                          ("2026-12-19", "00:00", "01:00", 1), ("2026-12-19", "01:00", "01:10", 0)])
        self.assertEqual(len(self.run_("2026-12-19T00:00", "2026-12-19T23:59", 1440)), 1)
        self.assertEqual(self.run_("2026-12-19T00:00", "2026-12-19T23:59")[-1]["До (МСК)"], "24:00")

    def test_no_false_zeros(self):
        """После последнего сбора и до начала истории строк нет — об этом сказано."""
        r = self.run_("2026-12-20T17:00", "2026-12-20T23:00")
        self.assertEqual([x["До (МСК)"] for x in r], ["18:00", "18:10"])
        self.assertIn("2026-12-20 18:10", self.notes[0])
        self.assertEqual(self.run_("2026-11-20T00:00", "2026-12-02T00:00", 1440)[0]["Дата"], "2026-12-01")
        with self.assertRaisesRegex(ValueError, "нет"):
            self.run_("2026-12-20T18:15", "2026-12-20T18:25")

    def test_groups_goods_and_discount(self):
        self.order("2026-12-19 10:01", 1, 1, 1000, 600, posting="x")
        self.order("2026-12-19 10:01", 2, 3, 2000, 1400, posting="x")
        self.order("2026-12-19 10:02", 3, 1, 500)
        self.order("2026-12-19 10:03", 1, 9, scheme="rFBS")
        r = self.run_("2026-12-19T10:00", "2026-12-19T11:00", by="group", blocks=("orders", "paid"))
        self.assertEqual([(x["Группа"], x["Заказов"], x["Заказано, шт"]) for x in r], [("7сд", 1, 4), ("pb", 1, 1)])
        self.assertEqual((r[0]["Средняя цена продавца, ₽"], r[0]["Платит покупатель, ₽"], r[0]["Скидка Озона, %"]),
                         (1750, 1200, 31.43))
        self.assertIsNone(r[1]["Скидка Озона, %"])
        r = self.run_("2026-12-19T10:00", "2026-12-19T11:00", by="sku", goods="A2, pb")
        self.assertEqual([(x["SKU"], x["Товар"]) for x in r], [(2, "Карта 2"), (3, "Карта 3")])
        with self.assertRaisesRegex(ValueError, "8сд"):
            self.run_("2026-12-19T10:00", "2026-12-19T11:00", goods="7сд, 8сд")

    def test_empty_rows_and_limit(self):
        self.order("2026-12-19 10:01")
        self.assertEqual(len(self.run_("2026-12-19T00:00", "2026-12-20T00:00", 1, "sku", empty=False)), 1)
        with mock.patch.object(BT, "MAX_ROWS", 100), self.assertRaisesRegex(ValueError, "1 440"):
            self.run_("2026-12-19T00:00", "2026-12-20T00:00", 1, "sku")

    def test_stock_last_answer(self):
        def log(msk, sku, n):
            db.upsert("stock_log", [{"shop": "M1", "sku": sku, "at": self.utc(msk), "available": n}])
        log("2026-12-19 08:50", 1, 100)
        log("2026-12-19 08:51", 2, 50)
        log("2026-12-19 10:20", 1, 90)
        r = self.run_("2026-12-19T09:00", "2026-12-19T12:00", blocks=("stock",))
        self.assertEqual([(x["Остаток, шт"], x["Остаток на (МСК)"][-5:]) for x in r], [(150, "08:51"), (140, "10:20"), (140, "10:20")])
        r = self.run_("2026-12-20T08:00", "2026-12-20T11:00", blocks=("stock",))     # старше суток — не выдаём
        self.assertEqual([x["Остаток, шт"] for x in r], [90, 90, None])
        # до журнала — ежедневные снимки
        db.upsert("snap_stock_cluster", [{"shop": "M1", "date_msk": "2026-12-10", "sku": 1, "cluster_id": 1, "warehouse_id": w,
                                          "snapshot_at": self.utc("2026-12-10 06:00"), "available": 7} for w in (1, 2)])
        self.assertEqual(self.run_("2026-12-10T05:00", "2026-12-10T07:00", by="group", blocks=("stock",))[1]["Остаток, шт"], 14)

    def test_prices_only_by_sku(self):
        for h, p, c in ((9, 900, "GREEN"), (11, 850, "SUPER")):
            t = "2026-12-19 %02d:00:20" % h
            db.upsert("snap_price", [{"shop": "M1", "slot": t[:16], "snapshot_at": self.utc(t), "date_msk": t[:10], "product_id": 1,
                                      "sku": 1, "price": 1000, "marketing_seller_price": p, "color_index": c}])
        r = self.run_("2026-12-19T10:00", "2026-12-19T12:00", by="sku", blocks=("prices",))
        self.assertEqual([(x["Цена продавца по снимку, ₽"], x["Индекс цены"]) for x in r], [(900, "выгодная"), (850, "супервыгодная")])
        r = self.run_("2026-12-19T10:00", "2026-12-19T12:00", blocks=("orders", "prices"))
        self.assertNotIn("Индекс цены", r[0])
        self.assertTrue(self.notes)

    def test_ads_by_hour(self):
        db.upsert("hist_ad_campaign_day", [{"shop": "M1", "date_msk": "2026-12-19", "campaign_id": "5", "expense": 2400}])
        for m in range(60, 1440, 60):
            db.upsert("snap_ad_spend", [{"shop": "M1", "snapshot_at": self.utc("2026-12-19 %02d:00" % (m // 60)), "minute": m,
                                         "date_msk": "2026-12-19", "campaign_id": "5", "expense": m if m < 1380 else 1300}])
        r = self.run_("2026-12-19T00:00", "2026-12-20T00:00", blocks=("orders", "ads"))
        self.assertEqual([r[0]["Расход рекламы, ₽"], r[-1]["Расход рекламы, ₽"]], [60, 1100])
        self.assertAlmostEqual(self.run_("2026-12-19T00:00", "2026-12-20T00:00", 1440, blocks=("ads",))[0]["Расход рекламы, ₽"], 2400)
        with self.assertRaisesRegex(ValueError, "от часа"):
            self.run_("2026-12-19T00:00", "2026-12-20T00:00", 30, blocks=("ads",))

    def test_returns_and_reviews(self):
        db.upsert("hist_return", [
            {"shop": "M1", "return_id": 1, "type": "ClientReturn", "sku": 1, "quantity": 2,
             "return_date": self.utc("2026-12-19 10:30"), "final_moment": self.utc("2026-12-19 11:30")},
            {"shop": "M1", "return_id": 2, "type": "Cancellation", "sku": 1, "quantity": 5,
             "return_date": self.utc("2026-12-19 10:30"), "final_moment": self.utc("2026-12-19 11:40")}])
        db.upsert("hist_review", [{"shop": "M1", "review_id": str(i), "sku": 1, "rating": s,
                                   "published_at": self.utc("2026-12-19 10:15")} for i, s in enumerate((5, 4))])
        r = self.run_("2026-12-19T10:00", "2026-12-19T12:00", blocks=("returns", "reviews"))
        self.assertEqual([tuple(x.values())[4:] for x in r], [(2, 0, 2, 4.5, None), (0, 7, 0, None, None)])

    def test_list_and_files(self):
        self.order("2026-12-19 10:01:07", 1, 2, 1000, 700)
        self.order("2026-12-19 10:02")
        b = {"from": "2026-12-19T10:00", "to": "2026-12-19T10:02", "step": "orders"}
        r = server.api_bytime(dict(b, format="csv"))
        path = os.path.join(config.EXPORT_DIR, r["file"])
        with open(path, encoding="utf-8-sig") as f:
            rows = list(csv.reader(f, delimiter=";"))
        self.assertEqual((r["rows"], len(rows)), (1, 2))
        x = dict(zip(*rows))
        self.assertEqual((x["Время (МСК)"], x["Кол-во"], x["Скидка Озона, %"], x["Город"], x["Магазин"]),
                         ("10:01:07", "2", "30", "Тверь", "Shop1"))
        f = BT.export(dict(b, step="60"))["file"]
        self.assertIsNone(zipfile.ZipFile(os.path.join(config.EXPORT_DIR, f)).testzip())
        self.assertIn(f, [e["name"] for e in export.list_exports()])

    def test_bad_input(self):
        for kw in ({"b": "2026-12-19T09:00"}, {"a": ""}, {"step": 7}, {"by": "city"}, {"blocks": []}, {"blocks": ["x"]}):
            with self.assertRaises(ValueError, msg=str(kw)):
                self.run_(**dict({"a": "2026-12-19T10:00", "b": "2026-12-19T11:00"}, **kw))
