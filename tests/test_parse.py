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
