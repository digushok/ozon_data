"""«Уведомления Ozon» для Windows (notifier/ozon_alerts.py) и страница «Понятно, скрыть везде» (/alerts/dismiss)."""
import base64
import json
import os
import sys
import threading
import urllib.request
import xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer

from tests.base import DataTest
from tests import test_adalert as TA
from ozondata import adalert, db, server

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "notifier"))
import ozon_alerts as N  # noqa: E402

A = {"id": "M1|2026-12-13|g:6сд", "text": "Реклама birshop, 6 сд: 231 тыс. ₽ за 13.12, обычно 72 тыс. ₽ в день (×3,2)",
     "expense": 230600}


class NotifierLogicTest(DataTest):
    def test_show_once_and_again_when_grew(self):
        self.assertEqual(N.to_show([A], {}), [A])
        self.assertEqual(N.to_show([A], {A["id"]: 230600}), [])
        self.assertEqual(N.to_show([A], {A["id"]: 120000}), [A])          # вырос в 1,9 раза с прошлого показа
        self.assertEqual(N.forget_old({A["id"]: 1, "old": 2}, [A]), {A["id"]: 1})

    def test_toast_xml_and_powershell(self):
        x = N.toast_xml(A, "https://kucha.example:10000/")
        root = ET.fromstring(x)                     # правильный XML, кириллица и «&» экранированы
        texts = [t.text for t in root.iter("text")]
        self.assertEqual(texts, ["Резкий рост расхода на рекламу", A["text"]])
        acts = [a.get("arguments") for a in root.iter("action")]
        self.assertEqual(acts[0], "https://kucha.example:10000/")
        self.assertTrue(acts[1].startswith("https://kucha.example:10000/alerts/dismiss?id=M1%7C2026-12-13%7Cg"))
        ps = N.ps_script(x)
        b64 = ps.split("FromBase64String('")[1].split("'")[0]
        self.assertEqual(base64.b64decode(b64).decode("utf-8"), x)
        self.assertIn("CreateToastNotifier('%s')" % N.AUMID, ps)

    def test_norm_url(self):
        good = "https://kucha.tailc40790.ts.net:10000"
        for v in ("https://https://kucha.tailc40790.ts.net:10000/", "https://https//kucha.tailc40790.ts.net:10000/",
                  " kucha.tailc40790.ts.net:10000 ", "HTTPS://kucha.tailc40790.ts.net:10000//", good):
            self.assertEqual(N.norm_url(v), good, v)
        self.assertEqual(N.norm_url("http://127.0.0.1:8769/"), "http://127.0.0.1:8769")
        self.assertEqual(N.norm_url("https://"), "")

    def test_settings_roundtrip(self):
        os.environ["APPDATA"] = self.dir
        s = N.load_settings()
        self.assertEqual(s["url"], N.DEFAULT_URL)
        s["shown"]["x"] = 5.0
        s["url"] = "https://https//kucha.tailc40790.ts.net:10000/"      # сохранённый кривой адрес 1.0.0
        N.save_settings(s)
        self.assertEqual(N.load_settings()["shown"], {"x": 5.0})
        self.assertEqual(N.load_settings()["url"], N.DEFAULT_URL)


class DismissPageTest(DataTest):
    def test_fetch_and_dismiss_via_page(self):
        TA.AdAlertTest.fill(self)
        adalert.rebuild("M1", today=TA.day(12))
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d" % srv.server_port
        try:
            # опрос программы — тот же /api/alerts (active() смотрит на настоящую дату — подменяем таблицу)
            db.connect().execute("DELETE FROM ads_alert WHERE date_msk<?", (TA.day(12),))
            db.connect().execute("UPDATE ads_alert SET date_msk=date('now','+3 hours')")
            al = N.fetch_alerts(url)
            self.assertTrue(al)
            with urllib.request.urlopen(N.dismiss_url(url, [al[0]["id"]])) as r:
                page = r.read().decode("utf-8")
            self.assertIn("скрыто во всех программах", page)
            self.assertNotIn(al[0]["id"], [a["id"] for a in N.fetch_alerts(url)])
            with urllib.request.urlopen(url + "/alerts/dismiss?all=1") as r:
                self.assertIn("Других уведомлений нет", r.read().decode("utf-8"))
            self.assertEqual(json.loads(json.dumps(N.fetch_alerts(url))), [])
        finally:
            srv.shutdown()
            srv.server_close()
