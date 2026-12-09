import http.client
import io
import json
import os
import sqlite3
import threading
import unittest
import zipfile
from http.server import ThreadingHTTPServer

from tests.base import DataTest
from ozondata import backup, config, db, server, shops


class BackupTest(DataTest):
    def setUp(self):
        super().setUp()
        config.ensure_dirs()
        self.codes = self.add_shops(2, perf=True)
        shops.save({"code": self.codes[0], "api_key": "APIKEY-very-secret-123",
                    "perf_client_secret": "PERFSECRET-very-secret-456"})
        db.connect().execute("CREATE TABLE IF NOT EXISTS t_backup (x INTEGER)")
        db.connect().execute("INSERT INTO t_backup VALUES (42)")
        config.save_settings({"launch_dates": {"M1|g": "2026-11-01"}})
        os.makedirs(os.path.join(config.RAW_DIR, "M1", "seller"), exist_ok=True)
        with open(os.path.join(config.RAW_DIR, "M1", "seller", "a.json.gz"), "wb") as f:
            f.write(b"raw-bytes")
        with open(os.path.join(config.LOG_DIR, "app.log"), "w") as f:
            f.write("log line\n")

    def _zip(self, parts):
        path, name, ctype = backup.make(parts)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        self.assertEqual(ctype, "application/zip")
        self.assertRegex(name, r"^ozon_data_backup_\d{4}-\d\d-\d\d_\d{4}\.zip$")
        return zipfile.ZipFile(path), path

    def test_selected_only(self):
        z, _ = self._zip("db,settings,shops")
        names = set(z.namelist())
        self.assertEqual(names, {"README.txt", "ozon.db", "settings.json", "shops_public.json"})
        self.assertEqual(json.loads(z.read("settings.json"))["launch_dates"], {"M1|g": "2026-11-01"})
        pub = json.loads(z.read("shops_public.json"))["shops"]
        self.assertEqual([s["code"] for s in pub], self.codes)
        self.assertIn("Как восстановить", z.read("README.txt").decode("utf-8"))

    def test_no_secrets_without_keys(self):
        z, _ = self._zip(["db", "settings", "shops", "raw", "logs"])
        self.assertIn("raw/M1/seller/a.json.gz", z.namelist())
        self.assertIn("logs/app.log", z.namelist())
        self.assertNotIn("shops.json", z.namelist())
        for n in z.namelist():   # ни в одном файле, включая базу, нет ни ключей, ни полей с ними
            data = z.read(n)
            for word in (b"api_key", b"perf_client_secret", b"APIKEY-very-secret-123",
                         b"PERFSECRET-very-secret-456", b"key1", b"client_id"):
                self.assertNotIn(word, data, "%s: %s" % (n, word))

    def test_keys_included_when_asked(self):
        z, _ = self._zip("settings,keys")
        self.assertEqual(set(z.namelist()), {"README.txt", "settings.json", "shops.json"})
        full = json.loads(z.read("shops.json"))["shops"]
        self.assertEqual(full[0]["api_key"], "APIKEY-very-secret-123")
        self.assertEqual(full[0]["perf_client_secret"], "PERFSECRET-very-secret-456")

    def test_db_only_is_sqlite(self):
        path, name, ctype = backup.make(["db"])
        try:
            self.assertTrue(name.endswith(".db"))
            with open(path, "rb") as f:
                self.assertEqual(f.read(16), b"SQLite format 3\x00")
            c = sqlite3.connect(path)
            self.assertEqual(c.execute("SELECT x FROM t_backup").fetchone()[0], 42)
            c.close()
        finally:
            os.remove(path)

    def test_bad_parts(self):
        with self.assertRaises(ValueError):
            backup.make("db,passwords")
        with self.assertRaises(ValueError):
            backup.make("")

    def test_info_and_cleanup(self):
        d = {p["key"]: p for p in backup.info()["parts"]}
        self.assertTrue(d["db"]["default"])
        self.assertFalse(d["keys"]["default"])
        self.assertFalse(d["logs"]["default"])
        self.assertTrue(d["raw"]["default"])
        self.assertEqual(d["raw"]["files"], 1)
        stale = os.path.join(config.EXPORT_DIR, backup.TMP_PREFIX + "x.zip.part")
        open(stale, "w").close()
        keep = os.path.join(config.EXPORT_DIR, "export_x.zip")
        open(keep, "w").close()
        backup.cleanup()
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.exists(keep))

    def test_http(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def get(path):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=30)
            c.request("GET", path)
            r = c.getresponse()
            return r, r.read()

        r, body = get("/download/ozon.db")
        self.assertEqual(r.status, 200)
        self.assertEqual(body[:16], b"SQLite format 3\x00")
        r, body = get("/download/backup?parts=db")
        self.assertEqual(body[:16], b"SQLite format 3\x00")
        r, body = get("/download/backup?parts=db%2Csettings%2Cshops")
        self.assertEqual(r.status, 200)
        self.assertIn("ozon_data_backup_", r.getheader("Content-Disposition"))
        z = zipfile.ZipFile(io.BytesIO(body))
        self.assertEqual(set(z.namelist()), {"README.txt", "ozon.db", "settings.json", "shops_public.json"})
        r, _ = get("/download/backup?parts=nope")
        self.assertEqual(r.status, 400)
        # временные файлы удалены после отдачи
        self.assertEqual([n for n in os.listdir(config.EXPORT_DIR) if n.startswith(backup.TMP_PREFIX)], [])


if __name__ == "__main__":
    unittest.main()
