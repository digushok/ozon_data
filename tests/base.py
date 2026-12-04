"""Каждый тест — в своей пустой папке данных, Озон заменён демо-Озоном (MockOzon)."""
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("OZON_DATA_DIR", tempfile.mkdtemp(prefix="ozon_data_test_"))

from ozondata import config, db, shops  # noqa: E402

FIX = os.path.join(ROOT, "tests", "fixtures")


def fixture(name):
    import json
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return json.load(f)


class DataTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ozon_data_test_")
        db.close_all()
        config.DATA_DIR = self.dir
        config.DB_PATH = os.path.join(self.dir, "ozon.db")
        config.RAW_DIR = os.path.join(self.dir, "raw")
        config.LOG_DIR = os.path.join(self.dir, "logs")
        config.EXPORT_DIR = os.path.join(self.dir, "exports")
        config.SHOPS_PATH = os.path.join(self.dir, "shops.json")
        config.SETTINGS_PATH = os.path.join(self.dir, "settings.json")

    def tearDown(self):
        db.close_all()
        shutil.rmtree(self.dir, ignore_errors=True)

    _ids = iter(range(1000, 10 ** 6, 10))

    def add_shops(self, n=2, perf=False):
        base = next(DataTest._ids)  # свой Client-Id в каждом тесте: ограничители частоты запросов — по Client-Id
        for i in range(n):
            s = {"name": "Shop%d" % (i + 1), "client_id": str(base + i), "api_key": "key%d" % i}
            if perf:
                s.update(perf_client_id="p%d" % i, perf_client_secret="s%d" % i)
            shops.save(s)
        return [s["code"] for s in shops.all_shops()]
