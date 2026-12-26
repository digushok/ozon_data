"""Конкуренты WB: список, сбор с открытой карточки (мок), витрина comp_wb_*, событие competitor_price."""
from tests.base import DataTest
from ozondata import competitors, config, db, events, mart, probe, runner, shops
from ozondata.clients import WbClient
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731


class ParseTest(DataTest):
    def test_parse_input(self):
        self.assertEqual(competitors.parse_input("https://www.wildberries.ru/catalog/169684889/detail.aspx?size=1")[:2],
                         ("wb", "169684889"))
        self.assertEqual(competitors.parse_input(" 211695539 ")[:2], ("wb", "211695539"))
        self.assertEqual(competitors.parse_input("https://www.ozon.ru/product/karta-pamyati-64-gb-1234567/")[:2],
                         ("ozon", "1234567"))
        self.assertEqual(competitors.parse_input("1234567", "ozon")[:2], ("ozon", "1234567"))
        with self.assertRaises(ValueError):
            competitors.parse_input("https://example.com/x")

    def test_parse_wb_kopecks_and_old_format(self):
        p = MockOzon().wb_product(100001)
        r = competitors.parse_wb(p)
        self.assertEqual(r["price"], 799.0)          # в ответе — копейки
        self.assertEqual(r["price_basic"], 1490.0)
        self.assertEqual(r["in_stock"], 120)
        self.assertEqual(r["seller"], "ООО Память")
        self.assertEqual(r["feedbacks"], 5321)
        out = competitors.parse_wb(MockOzon().wb_product(100003))   # нет в наличии — цены нет
        self.assertIsNone(out["price"])
        self.assertEqual(out["in_stock"], 0)
        old = competitors.parse_wb({"id": 1, "name": "x", "salePriceU": 12345, "priceU": 20000, "sizes": []})
        self.assertEqual((old["price"], old["price_basic"]), (123.45, 200.0))


class CollectTest(DataTest):
    def setUp(self):
        super().setUp()
        self.codes = self.add_shops(2)
        for c in self.codes:
            shops.set_caps(c, {"seller": True, "premium_pro": True})
        runner.run("all", "products", opener=MockOzon(), sleep=NOSLEEP)
        self.group = db.rows("SELECT group_key FROM sku_groups WHERE shop='M1' AND sku=9001")[0]["group_key"]
        for a in ("100001", "https://www.wildberries.ru/catalog/100002/detail.aspx", "100003", "999999"):
            competitors.save("M1", self.group, a)
        competitors.save("M1", self.group, "https://www.ozon.ru/product/x-5555555/")
        competitors.save("M2", "другая", "100001")

    def test_collect_idempotent_not_found_and_dedup(self):
        m = MockOzon()
        r1 = runner.run("all", "competitors", opener=m, sleep=NOSLEEP)
        self.assertEqual(r1["status"], "ok", r1["summary"])
        wb_calls = [c for c in m.calls if c.startswith("/cards/")]
        self.assertEqual(len(wb_calls), 1, "nm_id нескольких магазинов — одним запросом")
        n1 = db.counts()["snap_competitor_price"]
        self.assertEqual(n1, 6)
        runner.run("all", "competitors", opener=MockOzon(), sleep=NOSLEEP, slot=r1["slot"])
        self.assertEqual(db.counts()["snap_competitor_price"], n1, "повторный сбор не плодит дубли")
        st = {r["article"]: r for r in db.rows("SELECT * FROM snap_competitor_price WHERE shop='M1'")}
        self.assertEqual(st["999999"]["status"], "not_found")
        self.assertEqual(st["100001"]["status"], "ok")
        self.assertEqual(st["100001"]["price"], 799.0)
        self.assertEqual(st["5555555"]["price"], 1250.5)
        self.assertEqual(st["5555555"]["marketplace"], "ozon")
        day = st["5555555"]["date_msk"]
        stats = competitors.daily_stats("M1", marketplace="ozon")
        self.assertEqual(stats[self.group, day]["median"], 1250.5)
        self.assertEqual(stats[self.group, day]["count"], 1)
        # пауза — больше не собирается
        competitors.set_active("M1", self.group, "wb", "100002", False)
        self.assertNotIn("100002", [r["article"] for r in competitors.active_wb("M1")])
        lst = {c["article"]: c for c in competitors.listing("M1", self.group)}
        self.assertEqual(lst["100001"]["last"]["price"], 799.0)
        self.assertTrue(lst["5555555"]["collect"])

    def test_public_ozon(self):
        from ozondata.ozon_card import parse_card
        html = """<div id="state-webPrice-1" data-state='{&quot;price&quot;:&quot;1 299 ₽&quot;}'></div>"""
        self.assertEqual(parse_card(html, "123")["price"], 1299)
        self.assertEqual(parse_card("captcha", "123")["status"], "no_price")
        other = '<link rel="canonical" href="https://www.ozon.ru/product/456/">'
        self.assertEqual(parse_card(other + html, "123")["status"], "wrong_sku")
        m = MockOzon(fail={"/product/5555555/": 403})
        runner.run("M1", "competitors", opener=m, sleep=NOSLEEP)
        row = db.rows("SELECT * FROM snap_competitor_price WHERE marketplace='ozon'")[0]
        self.assertEqual(row["status"], "blocked")
        self.assertIsNone(row["price"])
        self.assertFalse(competitors.daily_stats("M1", marketplace="ozon"))
        competitors.set_active("M1", self.group, "ozon", "5555555", False)
        m = MockOzon()
        runner.run("M1", "competitors", opener=m, sleep=NOSLEEP)
        self.assertNotIn("/product/5555555/", m.calls)

    def test_v2_fallback(self):
        m = MockOzon()
        m.wb_format = "v2"           # v4 отвечает 404 — сборщик пробует запасной адрес
        r = runner.run("M1", "competitors", opener=m, sleep=NOSLEEP)
        self.assertEqual(r["status"], "ok", r["summary"])
        self.assertEqual(db.rows("SELECT price FROM snap_competitor_price WHERE article='100001'")[0]["price"], 799.0)

    def test_wb_error_does_not_break_run(self):
        m = MockOzon(fail={"/cards/v4/detail": 503})
        r = runner.run("M1", "all", opener=m, sleep=NOSLEEP)
        st = {x["collector"]: x["status"] for x in r["items"]}
        self.assertEqual(st["competitors_wb"], "error")
        self.assertEqual(st["prices"], "ok")
        self.assertEqual(r["status"], "partial")
        self.assertEqual(st["competitors_ozon"], "ok")
        ozon = db.rows("SELECT status, price FROM snap_competitor_price WHERE shop='M1' AND marketplace='ozon'")
        self.assertEqual([(x["status"], x["price"]) for x in ozon], [("ok", 1250.5)])
        rows = db.rows("SELECT status FROM snap_competitor_price WHERE shop='M1' AND marketplace='wb'")
        self.assertTrue(rows and all(x["status"] == "error" for x in rows))
        self.assertGreater(db.counts()["mart_daily_sku"], 0)

    def test_probe_wb_unavailable_is_skipped(self):
        res = probe.run(shops.get("M1"), opener=MockOzon(fail={"/cards/v4/detail": 403}))
        wb = [r for r in res["results"] if r["api"] == "wb_public"]
        self.assertEqual(wb[0]["status"], "skipped")
        self.assertFalse(res["caps"]["wb_public"])
        res = probe.run(shops.get("M1"), opener=MockOzon())
        self.assertTrue(res["caps"]["wb_public"])


class MartEventTest(DataTest):
    def _snap(self, d, prices, group="G1"):
        rows = []
        for i, p in enumerate(prices):
            rows.append({"shop": "M1", "group_key": group, "marketplace": "wb", "article": str(100 + i),
                         "slot": d + "T06:00", "snapshot_at": d + "T03:30:00Z", "date_msk": d,
                         "price": p, "in_stock": 0 if i == 0 else 5, "status": "ok" if p else "not_found"})
        db.upsert("snap_competitor_price", rows)

    def setUp(self):
        super().setUp()
        self.add_shops(1)
        db.upsert("dim_sku", [{"shop": "M1", "sku": s, "product_id": s, "offer_id": "A%d" % s} for s in (1, 2)])
        db.upsert("sku_groups", [{"shop": "M1", "sku": s, "group_key": "G1", "source": "manual"} for s in (1, 2)])
        self.d1 = (config.now_msk().date().fromordinal(config.now_msk().date().toordinal() - 2)).isoformat()
        self.d2 = (config.now_msk().date().fromordinal(config.now_msk().date().toordinal() - 1)).isoformat()
        db.upsert("snap_price", [{"shop": "M1", "slot": self.d2 + "T06:00", "snapshot_at": self.d2 + "T03:00:00Z",
                                  "date_msk": self.d2, "product_id": 1, "sku": 1, "marketing_seller_price": 1100}])

    def test_marketplaces_are_separate(self):
        self._snap(self.d2, [700, 900])
        db.upsert("snap_competitor_price", [
            {"shop": "M1", "group_key": "G1", "article": str(100 + i), "marketplace": "ozon",
             "slot": self.d2 + "T06:00", "snapshot_at": self.d2 + "T03:00:00Z",
             "date_msk": self.d2, "price": price, "status": "ok"}
            for i, price in enumerate([900, 1100])])
        mart.rebuild("M1")
        row = db.rows("SELECT * FROM mart_daily_sku WHERE shop='M1' AND sku=1 AND date_msk=?", (self.d2,))[0]
        self.assertEqual(row["comp_wb_median"], 800)
        self.assertEqual(row["comp_ozon_median"], 1000)
        self.assertEqual(row["comp_ozon_min"], 900)
        self.assertEqual(row["comp_ozon_gap_median"], 10)
        self.assertEqual(row["comp_ozon_count"], 2)

    def test_mart_median_min(self):
        self._snap(self.d1, [1000, 800, 1200, None])
        # тот же день позже: берётся последний снимок дня
        db.upsert("snap_competitor_price", [{"shop": "M1", "group_key": "G1", "marketplace": "wb", "article": "100",
                                             "slot": self.d1 + "T18:00", "snapshot_at": self.d1 + "T15:00:00Z",
                                             "date_msk": self.d1, "price": 900, "in_stock": 3, "status": "ok"}])
        self._snap(self.d2, [1000, 1000, 1000])
        mart.rebuild("M1")
        r = {(x["sku"], x["date_msk"]): x for x in db.rows("SELECT * FROM mart_daily_sku WHERE shop='M1'")}
        a = r[(1, self.d1)]
        self.assertEqual(a["comp_wb_count"], 3)
        self.assertEqual(a["comp_wb_min"], 800)
        self.assertEqual(a["comp_wb_median"], 900)
        self.assertEqual(a["comp_wb_in_stock"], 3)
        self.assertEqual(r[(2, self.d1)]["comp_wb_median"], 900, "одинаково для всех SKU группы")
        self.assertAlmostEqual(r[(1, self.d2)]["comp_wb_gap_median"], 10.0)
        s = mart.series("M1", "comp_wb_median", self.d1, self.d2)
        self.assertTrue(s["items"])

    def test_event_competitor_price(self):
        self._snap(self.d1, [1000, 1000, 1000])
        self._snap(self.d2, [1100, 1100, 1000])         # медиана 1000 → 1100: +10 %
        events.rebuild("M1")
        ev = db.rows("SELECT * FROM events WHERE shop='M1' AND type='competitor_price'")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["scope"], "group")
        self.assertEqual(ev[0]["group_key"], "G1")
        self.assertEqual(ev[0]["date_msk"], self.d2)
        self.assertAlmostEqual(ev[0]["change_pct"], 10.0)
        config.save_settings({"event_competitor_pct": 15})
        events.rebuild("M1")
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM events WHERE type='competitor_price'")[0]["n"], 0)

    def test_rename_group_moves_competitors(self):
        from ozondata import groups
        competitors.save("M1", "G1", "100001")
        self._snap(self.d1, [1000])
        groups.rename("M1", "G1", "G2")
        self.assertEqual([c["group_key"] for c in competitors.listing("M1")], ["G2"])
        self.assertEqual({r["group_key"] for r in db.rows("SELECT group_key FROM snap_competitor_price")}, {"G2"})

    def test_wb_client_batches(self):
        m = MockOzon()
        got = WbClient({"code": "M1"}, opener=m, sleep=NOSLEEP).detail([100001, 100004, 1])
        self.assertEqual(sorted(p["id"] for p in got), [100001, 100004])
