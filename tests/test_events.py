from tests.base import DataTest
from datetime import date, timedelta

from ozondata import config, db, discount, events, runner, shops
from ozondata.collectors import ads
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731
D0 = date(2026, 11, 1)


def day(n):
    return (D0 + timedelta(days=n)).isoformat()


def utc(n, hour):
    """День n, час по Москве → UTC ISO."""
    return "%sT%02d:00:00Z" % (day(n), hour - 3) if hour >= 3 else "%sT%02d:00:00Z" % (day(n - 1), hour + 21)


class EventsTest(DataTest):
    def setUp(self):
        super().setUp()
        db.upsert("sku_groups", [{"shop": "M1", "sku": s, "group_key": "Карта 01.11", "source": "auto"}
                                 for s in (1, 2)])
        rows = []
        # SKU 1: 10 дней по 1000 ₽ (покупатель платит 900), с 11-го дня — 800 ₽ (платит 680, скидка Озона 15 %)
        for n in range(20):
            for h, sku in ((10, 1), (14, 1), (16, 2)):
                price = (1000 if n < 10 else 800) if sku == 1 else 500
                cp = (900 if n < 10 else 680) if sku == 1 else 450
                rows.append({"shop": "M1", "scheme": "FBO", "posting_number": "P-%d-%d-%d" % (n, h, sku), "sku": sku,
                             "created_at": utc(n, h), "date_msk": day(n), "status": "delivered", "quantity": 1,
                             "price": price, "customer_price": cp})
        rows.append({"shop": "M1", "scheme": "FBO", "posting_number": "C-1", "sku": 1, "created_at": utc(5, 11),
                     "date_msk": day(5), "status": "cancelled", "quantity": 5, "price": 1, "customer_price": 1})
        db.upsert("hist_posting_item", rows)

    def test_price_events_and_windows(self):
        events.rebuild("M1")
        ev = db.rows("SELECT * FROM events WHERE type='seller_price'")
        self.assertEqual(len(ev), 1, ev)
        e = ev[0]
        self.assertEqual((e["sku"], e["date_msk"], e["at_msk"], e["old_value"], e["new_value"]),
                         (1, day(10), day(10) + " 10:00", "1000", "800"))
        self.assertEqual(e["precision"], "order")
        # цену поменял продавец — отдельного события «цена для покупателя» в этот день нет
        self.assertFalse(db.rows("SELECT 1 FROM events WHERE type='buyer_price'"))
        w = {r["hours"]: r for r in db.rows("SELECT * FROM event_windows WHERE event_key=?", (e["event_key"],))}
        self.assertEqual(sorted(w), [12, 24])
        # 12 ч: после — заказы в 10:00 и 14:00; до — те же часы сутками раньше (отмена не считается)
        self.assertEqual((w[12]["orders_before"], w[12]["orders_after"]), (2, 2))
        self.assertEqual((w[12]["seller_price_before"], w[12]["seller_price_after"]), (1000, 800))
        self.assertEqual((w[12]["ozon_disc_before"], w[12]["ozon_disc_after"], w[12]["ozon_disc_change"]),
                         (10, 15, 5))
        self.assertEqual(w[12]["group_share_before"], 66.7)
        self.assertEqual(w[12]["complete"], 1)
        # пересчёт даёт те же ключи; комментарий к авто-событию сохраняется
        events.save_manual({"shop": "M1", "event_key": e["event_key"], "comment": "снизили до рабочей"})
        events.rebuild("M1")
        again = db.rows("SELECT * FROM events WHERE type='seller_price'")
        self.assertEqual([x["event_key"] for x in again], [e["event_key"]])
        self.assertEqual(again[0]["comment"], "снизили до рабочей")

    def test_snapshot_events(self):
        db.upsert("snap_action", [{"shop": "M1", "date_msk": day(3), "action_id": 77, "title": "Чёрная пятница"}])
        db.upsert("snap_action_product", [
            {"shop": "M1", "date_msk": day(2), "action_id": 70, "product_id": 1, "sku": 1, "collected_at": utc(2, 7)},
            {"shop": "M1", "date_msk": day(3), "action_id": 70, "product_id": 1, "sku": 1, "collected_at": utc(3, 7)},
            {"shop": "M1", "date_msk": day(3), "action_id": 77, "product_id": 1, "sku": 1, "collected_at": utc(3, 7)},
            {"shop": "M1", "date_msk": day(4), "action_id": 77, "product_id": 1, "sku": 1, "collected_at": utc(4, 7)}])
        stock = []
        for n, (a, b) in ((2, (10, 5)), (3, (8, 0)), (4, (3, 4))):
            for cl, v in (("Москва", a), ("Казань", b)):
                stock.append({"shop": "M1", "date_msk": day(n), "snapshot_at": utc(n, 7), "sku": 1, "cluster_id": cl,
                              "warehouse_id": 1, "cluster_name": cl, "available": v})
        db.upsert("snap_stock_cluster", stock)
        db.upsert("snap_price", [{"shop": "M1", "slot": day(2) + "T%02d:00" % h, "snapshot_at": utc(2, h),
                                  "date_msk": day(2), "product_id": 1, "sku": 1, "price": 1000,
                                  "auto_action_enabled": 1 if h < 12 else 0,
                                  "color_index": "COLOR_INDEX_GREEN" if h < 15 else "COLOR_INDEX_RED"}
                                 for h in (6, 9, 12, 15)])
        db.upsert("snap_ad_bid", [
            {"shop": "M1", "date_msk": day(n), "snapshot_at": utc(n, 7), "campaign_id": "search_promo", "sku": 1,
             "payment": "CPO", "bid": b, "enabled": 1, "bid_changed_at": utc(3, 5) if n == 3 else None}
            for n, b in ((2, 7.0), (3, 8.5))])
        events.rebuild("M1")
        got = {(r["type"], r["date_msk"], r["cluster"] or r["new_value"]): r for r in db.rows("SELECT * FROM events")}
        self.assertIn(("action_in", day(3), "Чёрная пятница"), got)
        self.assertIn(("action_out", day(4), None), got)
        self.assertIn(("cluster_out", day(3), "Казань"), got)
        self.assertIn(("cluster_in", day(4), "Казань"), got)
        self.assertIn(("auto_action", day(2), "выкл"), got)
        self.assertIn(("price_index", day(2), "красный"), got)
        bid = got[("ad_bid", day(3), "8.5")]
        self.assertEqual((bid["at_msk"], bid["precision"]), (day(3) + " 05:00", "exact"))
        # мало остатка: 3+4 шт при продажах ~2 шт/день — меньше 7 дней
        low = [r for r in got.values() if r["type"] == "stock_low"]
        self.assertEqual([r["date_msk"] for r in low], [day(3)])

    def test_manual_event(self):
        key = events.save_manual({"shop": "M1", "type": "cluster_refused", "at_msk": day(12) + " 09:00",
                                  "scope": "group", "group_key": "Карта 01.11", "cluster": "Казань",
                                  "comment": "не приняли поставку"})
        w = db.rows("SELECT * FROM event_windows WHERE event_key=? AND hours=24", (key,))[0]
        self.assertEqual((w["orders_before"], w["orders_after"]), (3, 3))
        events.rebuild("M1")                       # авто-пересчёт ручное не трогает
        self.assertEqual(len(db.rows("SELECT 1 FROM events WHERE source='manual'")), 1)
        lst = events.listing({"shop": "M1", "source": "manual", "hours": 24})
        self.assertEqual(lst["events"][0]["orders_after"], 3)
        with self.assertRaises(ValueError):
            events.delete_manual("M1", db.rows("SELECT event_key FROM events WHERE source='auto' LIMIT 1")[0]["event_key"]
                                 if db.rows("SELECT 1 FROM events WHERE source='auto'") else "seller_price:x")
        events.delete_manual("M1", key)
        self.assertFalse(db.rows("SELECT 1 FROM events WHERE source='manual'"))
        self.assertFalse(db.rows("SELECT 1 FROM event_windows WHERE event_key=?", (key,)))


class DiscountTest(EventsTest):
    def test_batch_start_and_curve(self):
        runner.derived("M1")
        b = db.rows("SELECT * FROM discount_batch")[0]
        # цена 1000 → 800: ровно на 20 % ниже первой продажи — старт по правилу «Поставок»
        self.assertEqual((b["start_date"], b["start_rule"], b["first_price"], b["start_price"]),
                         (day(10), "drop", 1000, 800))
        c = {r["day_n"]: r for r in db.rows("SELECT * FROM discount_curve WHERE level='group'")}
        self.assertIn(-10, c)
        # день 0: 2 шт по 800/680 (85 %) и 1 шт 500/450 (90 %)
        self.assertEqual((c[0]["units"], c[0]["paid_share_median"], c[0]["paid_share_p75"]), (3, 85, 90))
        self.assertEqual(c[0]["ozon_disc_mean"], round(100 - 1810 / 2100 * 100, 2))
        self.assertTrue(db.rows("SELECT 1 FROM discount_curve WHERE level='shop' AND day_n=0"))
        self.assertTrue(db.rows("SELECT 1 FROM discount_curve WHERE level='sku' AND item='1'"))
        eff = db.rows("SELECT * FROM discount_event_effect WHERE type='seller_price' AND hours=24")[0]
        self.assertEqual(eff["disc_change_median"], 5)
        # старт вручную
        discount.set_launch("M1", "Карта 01.11", day(12))
        b = db.rows("SELECT * FROM discount_batch")[0]
        self.assertEqual((b["start_date"], b["start_rule"]), (day(12), "manual"))
        v = discount.view({"shop": "M1"})
        self.assertEqual(v["group"], "Карта 01.11")
        self.assertTrue(v["curve"])


class BidsTest(DataTest):
    def test_collect_bids(self):
        self.add_shops(1, perf=True)
        shops.set_caps("M1", {"seller": True, "ads": True, "ads_cpc": True, "ads_cpo": True})
        r = runner.run("M1", "ads", opener=MockOzon(), sleep=NOSLEEP)
        self.assertEqual(r["status"], "ok", r["summary"])
        rows = db.rows("SELECT * FROM snap_ad_bid ORDER BY payment, sku")
        cpc = [x for x in rows if x["payment"] == "CPC"]
        cpo = [x for x in rows if x["payment"] == "CPO"]
        self.assertEqual(len(cpc), 3)
        self.assertTrue(all(5 <= x["bid"] <= 30 for x in cpc), cpc)      # микрорубли → ₽
        self.assertEqual((cpo[0]["bid"], cpo[0]["bid_rub"], cpo[0]["enabled"]), (8.5, 75.0, 1))

    def test_parse(self):
        r = ads.parse_cpc_bids("M1", "2026-12-01", "x", 5, [{"sku": "9", "bid": "15000000", "targetCir": None},
                                                             {"sku": "bad"}])
        self.assertEqual([(x["sku"], x["bid"], x["campaign_id"]) for x in r], [(9, 15.0, "5")])


class SettingsTest(DataTest):
    def test_event_settings(self):
        s = config.save_settings({"event_windows_hours": "24, 12, 48", "promo_drop_pct": "25",
                                  "launch_dates": {"M1|A": "2026-11-05T00:00", "M1|B": ""}})
        self.assertEqual(s["event_windows_hours"], [12, 24, 48])
        self.assertEqual(s["promo_drop_pct"], 25)
        self.assertEqual(s["launch_dates"], {"M1|A": "2026-11-05"})
