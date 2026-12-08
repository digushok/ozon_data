from tests.base import DataTest, fixture
from ozondata.collectors import prices, products
from ozondata import groups


class ParseTest(DataTest):
    def test_products(self):
        prod, skus = products.parse_product_info("M1", fixture("product_info_list.json")["items"])
        self.assertEqual(len(prod), 4)
        self.assertTrue(all(p["shop"] == "M1" and p["product_id"] for p in prod))
        self.assertEqual({s["sku"] for s in skus} >= {9001, 9002, 9003, 9004}, True)

    def test_prices(self):
        items = fixture("product_prices.json")["items"]
        rows = prices.parse_prices("M1", items, "2026-12-04T06:00", "2026-12-04T03:01:00Z", "2026-12-04",
                                   {101: 9001, 102: 9002, 103: 9003, 104: 9004})
        self.assertEqual(len(rows), len(items))
        r = rows[0]
        self.assertEqual(r["sku"], 9001)
        self.assertIsInstance(r["price"], float)
        self.assertEqual(r["slot"], "2026-12-04T06:00")

    def test_price_details(self):
        rows = prices.parse_price_details("M2", fixture("price_details.json")["prices"], "2026-12-04T06:00",
                                          "2026-12-04T03:01:00Z", "2026-12-04")
        self.assertEqual(len(rows), 4)
        self.assertAlmostEqual(rows[0]["customer_price"], 852.45)
        self.assertEqual(rows[0]["ozon_discount_percent"], 18.5)


class GroupsTest(DataTest):
    def test_normalize_batches(self):
        a = groups.normalize("Карта памяти microSDXC 64 ГБ")
        self.assertEqual(a, groups.normalize("Карта памяти «microSDXC» 64 ГБ (партия 2)"))
        self.assertEqual(a, groups.normalize("Карта памяти microSDXC 64 ГБ v2"))
        self.assertNotEqual(a, groups.normalize("Карта памяти microSDXC 128 ГБ"))

    def test_propose_by_created_date(self):
        self.assertEqual(groups.propose("Карта", "A", "2026-11-20T22:30:00Z"), "2026-11-21")  # дата по Москве
        self.assertEqual(groups.propose("Карта (партия 2)", "A", None), "карта")               # нет даты — по названию
        self.assertEqual(groups.propose("Карта (партия 2)", "A", "2026-11-20T10:00:00Z", "name"), "карта")

    def test_modes_and_manual(self):
        from ozondata import runner, shops
        from ozondata.mock import MockOzon
        self.add_shops(1)
        runner.run("M1", "products", opener=MockOzon(), sleep=lambda s: None)
        g = {r["sku"]: r["group_key"] for r in groups.listing("M1")}
        # один день, но разные типы — разные группы; название «тип дата»
        self.assertEqual(g, {9001: "Карта памяти 01.11.2026", 9003: "Флеш-накопитель 01.11.2026",
                             9002: "Карта памяти 21.11.2026", 9004: "Внешний аккумулятор 21.11.2026"})
        groups.set_manual("M1", 9004, "Повербанки")
        groups.set_mode("name")
        g = {r["sku"]: r["group_key"] for r in groups.listing("M1")}
        self.assertEqual(g[9001], g[9002])            # по названию партии карт объединились
        self.assertEqual(g[9004], "Повербанки")       # ручная группа не тронута
        groups.set_mode("created")
        self.assertEqual({r["sku"]: r["group_key"] for r in groups.listing("M1")}[9003], "Флеш-накопитель 01.11.2026")

    def test_tolerance_and_types(self):
        card = lambda sku, d, t: {"sku": sku, "name": "x", "offer_id": "o", "created_at": d + "T09:00:00Z",
                                  "type_id": t, "type_name": {1: "Карта памяти", 2: "Флешка"}[t]}
        g = groups.assign([card(1, "2026-11-20", 1), card(2, "2026-11-21", 1), card(3, "2026-11-22", 1),
                           card(4, "2026-11-21", 2), card(5, "2026-11-19", 1)], [])
        self.assertEqual(g[5], "Карта памяти 19.11.2026")       # самая ранняя открывает группу
        self.assertEqual(g[1], g[5])                            # +1 день — та же партия
        self.assertEqual(g[2], "Карта памяти 21.11.2026")       # +2 дня от начала группы — уже новая
        self.assertEqual(g[3], g[2])
        self.assertEqual(g[4], "Флешка 21.11.2026")             # другой тип — отдельно
        # новая карточка присоединяется к уже существующей автогруппе того же типа, не к смешанной
        old = [{"group_key": "2026-11-20", "type_id": 1, "created_date": "2026-11-20"},
               {"group_key": "2026-11-20", "type_id": 2, "created_date": "2026-11-20"},
               {"group_key": "Партия А", "type_id": 1, "created_date": "2026-11-21"}]
        self.assertEqual(groups.assign([card(9, "2026-11-20", 1)], old)[9], "Партия А")
        self.assertEqual(groups.assign([card(9, "2026-11-20", 2)], old)[9], "Флешка 20.11.2026")

    def test_existing_groups_kept(self):
        from ozondata import db, runner
        from ozondata.mock import MockOzon
        self.add_shops(1)
        runner.run("M1", "products", opener=MockOzon(), sleep=lambda s: None)
        # как после старой версии: группы — просто даты, а 9004 ещё не было
        db.connect().execute("UPDATE sku_groups SET group_key='2026-11-21' WHERE sku IN (9002)")
        db.connect().execute("DELETE FROM sku_groups WHERE sku=9004")
        runner.run("M1", "products", opener=MockOzon(), sleep=lambda s: None)
        g = {r["sku"]: (r["group_key"], r["source"]) for r in groups.listing("M1")}
        self.assertEqual(g[9002], ("2026-11-21", "auto"))                       # старая группа не поменялась
        self.assertEqual(g[9004], ("Внешний аккумулятор 21.11.2026", "auto"))   # к ней чужой тип не добавлен
        groups.set_many("M1", [9002], "")                                       # «вернуть автоматическую»
        self.assertEqual({r["sku"]: r["group_key"] for r in groups.listing("M1")}[9002], "Карта памяти 21.11.2026")


class ShopNameTest(DataTest):
    def test_resolve_by_name(self):
        from ozondata import shops
        self.add_shops(2)
        self.assertEqual([s["code"] for s in shops.resolve("shop2")], ["M2"])
        self.assertEqual([s["code"] for s in shops.resolve("Shop1,M2")], ["M1", "M2"])
