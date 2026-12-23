"""Метка изменения базы: по ней страница выбрасывает посчитанное заранее."""
from ozondata import db, server

from .base import DataTest


class DataStampTest(DataTest):
    def test_changes_only_after_write(self):
        first = server.db_version()
        self.assertEqual(server.db_version(), first)          # чтение метку не меняет
        db.upsert("dim_cost", [{"shop": "M1", "sku": 1, "offer_id": "a", "cost": 10.0}])
        self.assertNotEqual(server.db_version(), first)
