import csv
import io
import os
import struct
import unittest
import zipfile

from tests.base import DataTest
from ozondata import db, export, parquet, shops, xlsx, runner
from ozondata.mock import MockOzon


class WritersTest(DataTest):
    rows = [(1, "Карта; «памяти»", 852.45, None), (2, None, 1.5, 7), (None, "x\ny", None, 2 ** 40)]
    cols = [("id", "INTEGER"), ("name", "TEXT"), ("price", "REAL"), ("big", "INTEGER")]

    def test_parquet_structure(self):
        p = os.path.join(self.dir, "t.parquet")
        parquet.write(p, [(n, parquet.sqlite_type(t)) for n, t in self.cols], self.rows)
        b = open(p, "rb").read()
        self.assertEqual(b[:4], b"PAR1")
        self.assertEqual(b[-4:], b"PAR1")
        self.assertGreater(struct.unpack("<I", b[-8:-4])[0], 0)
        try:
            import pyarrow.parquet as pq
        except Exception:
            raise unittest.SkipTest("pyarrow не установлен — проверена только структура файла")
        t = pq.read_table(p).to_pylist()
        self.assertEqual(t[0]["name"], "Карта; «памяти»")
        self.assertEqual(t[2]["big"], 2 ** 40)
        self.assertIsNone(t[1]["name"])

    def test_xlsx(self):
        p = os.path.join(self.dir, "t.xlsx")
        xlsx.write(p, [("t", [c[0] for c in self.cols], self.rows)])
        with zipfile.ZipFile(p) as z:
            self.assertIn("xl/worksheets/sheet1.xml", z.namelist())
            self.assertIn("Карта; «памяти»", z.read("xl/worksheets/sheet1.xml").decode())


class ExportTest(DataTest):
    def test_csv_for_excel(self):
        self.add_shops(1)
        shops.set_caps("M1", {"seller": True, "premium_pro": True})
        runner.run("M1", "all", opener=MockOzon(), sleep=lambda s: None)
        r = export.export(["snap_price", "dim_product"], "csv")
        self.assertTrue(os.path.exists(r["zip"]))
        raw = open(os.path.join(r["folder"], "snap_price.csv"), "rb").read()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "нужен BOM для Excel")
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig")), delimiter=";"))
        self.assertNotIn("shop", rows[0])          # внутренний ключ людям не показываем
        self.assertIn("collected_at", rows[0])
        self.assertEqual(rows[1][rows[0].index("shop_name")], "Shop1")  # вместо него — название магазина
        self.assertNotIn("M1", raw.decode("utf-8-sig"))
        self.assertEqual(len(rows) - 1, db.counts()["snap_price"])
        price = rows[1][rows[0].index("price")]
        self.assertNotIn(".", price)  # десятичная запятая
