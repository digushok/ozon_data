"""Новые партии из «Характеристик Ozon» (1.23.0): файл «артикул / ID → группа» — карточки сразу в свою группу."""
import json
import os

from tests.base import DataTest
from ozondata import config, db, groups


class CharsGroups(DataTest):
    def setUp(self):
        super().setUp()
        self.codes = self.add_shops(2)
        self.path = os.path.join(self.dir, "stat_groups.json")
        config.CHARS_GROUPS = self.path
        shop = self.codes[0]
        db.upsert("dim_sku", [{"shop": shop, "sku": 100 + i, "product_id": 500 + i, "offer_id": "8сд-%d" % v}
                              for i, v in enumerate((32, 64, 128))])
        db.upsert("dim_sku", [{"shop": shop, "sku": 99, "product_id": 499, "offer_id": "7сд-32"}])
        db.upsert("dim_product", [{"shop": shop, "product_id": 500 + i, "sku": 100 + i, "name": "Карта %d ГБ" % v,
                                   "created_at": "2026-12-16T09:00:00Z", "type_id": 1} for i, v in enumerate((32, 64, 128))]
                  + [{"shop": shop, "product_id": 499, "sku": 99, "name": "Карта 32 ГБ",
                      "created_at": "2026-12-16T08:00:00Z", "type_id": 1}])

    def write(self, items):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f, ensure_ascii=False)

    def groups(self):
        return {r["sku"]: (r["group_key"], r["source"]) for r in db.rows(
            "SELECT sku, group_key, source FROM sku_groups WHERE shop=?", (self.codes[0],))}

    def test_by_product_id_offer_and_client_id(self):
        from ozondata import shops
        cid = shops.get(self.codes[0])["client_id"]
        self.write([{"shop": self.codes[0], "product_id": 500, "offer_id": "x", "group": "8сд", "at": "2099-01-01T00:00:00"},
                    {"shop": "", "client_id": cid, "product_id": 0, "offer_id": "8СД-64", "group": "8сд", "at": "2099-01-01T00:00:00"},
                    {"shop": self.codes[1], "product_id": 502, "offer_id": "8сд-128", "group": "чужой", "at": "2099-01-01T00:00:00"}])
        groups.refresh_auto(self.codes[0])
        g = self.groups()
        self.assertEqual(g[100], ("8сд", "manual"))
        self.assertEqual(g[101], ("8сд", "manual"))
        self.assertEqual(g[102][1], "auto")             # заявка другого магазина — не наша
        self.assertNotEqual(g[99][0], "8сд")

    def test_manual_kept_old_ignored_no_file(self):
        groups.refresh_auto(self.codes[0])               # файла нет — всё как раньше
        self.assertTrue(all(s == "auto" for _, s in self.groups().values()))
        # автогруппа меняется на заявленную, а поправленную руками — не трогаем
        groups.set_manual(self.codes[0], 101, "моя")
        self.write([{"shop": self.codes[0], "product_id": p, "offer_id": "", "group": "8сд", "at": "2099-01-01T00:00:00"}
                    for p in (500, 501)] + [{"shop": self.codes[0], "product_id": 502, "group": "8сд", "at": "2000-01-01T00:00:00"}])
        groups.refresh_auto(self.codes[0])
        g = self.groups()
        self.assertEqual(g[100], ("8сд", "manual"))
        self.assertEqual(g[101], ("моя", "manual"))
        self.assertEqual(g[102][1], "auto")             # старая заявка (больше 60 дней) не действует

    def test_broken_file(self):
        with open(self.path, "w") as f:
            f.write("{oops")
        self.assertEqual(groups.chars_requests(self.codes[0]), [])
