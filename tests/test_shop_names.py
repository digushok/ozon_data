"""Магазины людям показываются по названию; код — только внутренний ключ, соответствие — в dim_shop."""
import csv
import io
import json
import logging
import os
import zipfile

from tests.base import DataTest
from ozondata import db, export, logs, runner, server, shops
from ozondata.mock import MockOzon


class DimShopTest(DataTest):
    def dim(self):
        return {r["shop"]: r for r in db.rows("SELECT * FROM dim_shop")}

    def test_filled_on_save_and_rename(self):
        codes = self.add_shops(2, perf=True)
        d = self.dim()
        self.assertEqual({c: d[c]["name"] for c in codes}, {codes[0]: "Shop1", codes[1]: "Shop2"})
        self.assertTrue(all(r["enabled"] == 1 for r in d.values()))
        shops.save({"code": codes[0], "name": "Дискон"})
        self.assertEqual(self.dim()[codes[0]]["name"], "Дискон")
        self.assertEqual(shops.label(codes[0]), "Дискон")
        shops.save({"code": codes[1], "enabled": False})
        self.assertEqual(self.dim()[codes[1]]["enabled"], 0)

    def test_no_secrets(self):
        self.add_shops(1, perf=True)
        cols = [r[1] for r in db.connect().execute("PRAGMA table_info(dim_shop)")]
        self.assertEqual(cols, ["shop", "name", "enabled", "updated_at"])
        dump = json.dumps(db.rows("SELECT * FROM dim_shop"), ensure_ascii=False)
        for secret in ("key0", "s0", "p0"):
            self.assertNotIn('"%s"' % secret, dump)

    def test_deleted_shop_kept_disabled(self):
        codes = self.add_shops(2)
        shops.delete(codes[1])
        d = self.dim()
        self.assertEqual(d[codes[1]]["enabled"], 0)
        self.assertEqual(d[codes[1]]["name"], "Shop2")
        self.assertEqual(shops.all_names()[codes[1]], "Shop2")   # подпись к старым запускам

    def test_readded_shop_gets_old_code_new_shop_does_not(self):
        codes = self.add_shops(2)
        shops.delete(codes[0])
        other = shops.save({"name": "Новый"})["code"]
        self.assertNotIn(other, codes)                     # чужая история новому магазину не достаётся
        again = shops.save({"name": "shop1", "client_id": "1", "api_key": "k"})["code"]
        self.assertEqual(again, codes[0])                  # добавили заново под тем же названием
        self.assertEqual(self.dim()[codes[0]]["enabled"], 1)

    def test_filled_by_collect_for_old_install(self):
        codes = self.add_shops(1)
        db.connect().execute("DELETE FROM dim_shop")              # установка до обновления: таблица пустая
        shops.set_caps(codes[0], {"seller": True})
        runner.run("Shop1", "prices", opener=MockOzon(), sleep=lambda s: None)
        self.assertEqual(self.dim()[codes[0]]["name"], "Shop1")

    def test_names_unique_and_resolve_by_name(self):
        codes = self.add_shops(2)
        with self.assertRaises(ValueError):
            shops.save({"name": "shop1"})
        self.assertEqual([s["code"] for s in shops.resolve("Shop2")], [codes[1]])
        self.assertEqual([s["code"] for s in shops.resolve("Shop1, Shop2")], codes)
        shops.save({"code": codes[0], "name": "Мой, магазин"})
        self.assertEqual([s["code"] for s in shops.resolve("Мой, магазин")], [codes[0]])


class VisibleNamesTest(DataTest):
    def test_export_and_preview_show_name(self):
        codes = self.add_shops(1)
        shops.save({"code": codes[0], "name": "Дискон"})
        shops.set_caps(codes[0], {"seller": True, "premium_pro": True})
        res = runner.run("Дискон", "all", opener=MockOzon(), sleep=lambda s: None)
        self.assertIn("Дискон", res["summary"])
        self.assertNotIn(codes[0], res["summary"])
        for fmt in ("csv", "xlsx"):
            r = export.export(["dim_product", "run_methods"], fmt, shops=[codes[0]])
            self.assertNotIn(codes[0], os.path.basename(r["zip"]))
            for f in r["files"]:
                p = os.path.join(r["folder"], f["file"])
                if fmt == "csv":
                    with open(p, encoding="utf-8-sig") as fh:
                        text = fh.read()
                    head = next(csv.reader(io.StringIO(text), delimiter=";"))
                    self.assertNotIn("shop", head)
                else:
                    with zipfile.ZipFile(p) as z:
                        text = "".join(z.read(n).decode("utf-8") for n in z.namelist() if n.endswith(".xml"))
                self.assertIn("Дискон", text)
                self.assertNotIn(">%s<" % codes[0], text)
                self.assertNotIn(";%s;" % codes[0], text)
        prev = server.api_preview({"table": "dim_product"})
        self.assertTrue(prev["rows"])
        self.assertEqual({r["shop"] for r in prev["rows"]}, {"Дискон"})
        st = server.api_state({})
        self.assertEqual(st["shop_names"][codes[0]], "Дискон")

    def test_log_uses_name(self):
        codes = self.add_shops(1)
        rec = logging.LogRecord("x", logging.INFO, __file__, 1, "%s: витрина, магазины %s", (codes[0], [codes[0]]), None)
        logs.ShopNames().filter(rec)
        self.assertEqual(rec.getMessage(), "Shop1: витрина, магазины ['Shop1']")
