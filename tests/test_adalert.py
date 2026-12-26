"""Уведомления о резком росте расхода на рекламу (adalert, 1.11.0)."""
import json
import os
from datetime import date, timedelta

from tests.base import DataTest
from ozondata import adalert, config, db, runner, shops
from ozondata.mock import MockOzon

# расход «Группы 6 сд» birshop из выгрузки Игоря 01–13.12.2026 (тыс. ₽)
G6 = [None, None, 51.2, 29.3, 57.5, 98.5, 90.8, 96.0, 71.8, 65.6, 69.5, 192.6, 230.6]


def day(i):
    return (date(2026, 12, 1) + timedelta(days=i)).isoformat()


class AdAlertTest(DataTest):
    def fill(self, shop="M1", extra=0.0):
        rows, bids = [], []
        for i, v in enumerate(G6):
            if v is not None:
                rows.append({"shop": shop, "date_msk": day(i), "campaign_id": "6", "title": "6 сд",
                             "expense": v * 1000})
            rows.append({"shop": shop, "date_msk": day(i), "campaign_id": "9", "title": "Смешанная",
                         "expense": 5000 + (extra if i == 12 else 0)})
        db.upsert("hist_ad_campaign_day", rows)
        db.upsert("snap_ad_bid", [{"shop": shop, "date_msk": day(12), "snapshot_at": day(12) + "T03:00:00Z",
                                   "campaign_id": "6", "sku": s, "payment": "CPC"} for s in (1, 2)]
                  + [{"shop": shop, "date_msk": day(12), "snapshot_at": day(12) + "T03:00:00Z",
                      "campaign_id": "9", "sku": s, "payment": "CPC"} for s in (1, 3)])
        db.upsert("sku_groups", [{"shop": shop, "sku": 1, "group_key": "6сд", "group_name": "6 сд"},
                                 {"shop": shop, "sku": 2, "group_key": "6сд", "group_name": "6 сд"},
                                 {"shop": shop, "sku": 3, "group_key": "5сд", "group_name": "5 сд"}])

    def test_example_from_export(self):
        self.fill()
        n = adalert.rebuild("M1", today=day(12))
        al = {(a["date"], a["kind"]): a for a in adalert.active(today=day(12))}
        self.assertEqual(n, 2)          # 12.12 и 13.12: группа 6 сд (≈ весь магазин — строка магазина не нужна)
        g = al[(day(12), "group")]
        self.assertEqual(g["title"], "6 сд")
        self.assertAlmostEqual(g["baseline"], 71800)
        self.assertAlmostEqual(g["ratio"], 3.21, places=2)
        self.assertTrue(g["partial"])
        self.assertIn("сегодня (пока что)", g["text"])
        self.assertIn("231 тыс. ₽", g["text"])
        self.assertIn("обычно 72 тыс. ₽", g["text"])
        self.assertFalse(al[(day(11), "group")]["partial"])
        self.assertNotIn((day(12), "campaign"), al)     # смешанная кампания не выросла

    def test_small_growth_and_min_rub(self):
        self.fill()
        # обычный день 5000 ₽, сегодня 15000 ₽: ×3, но +10 тыс. < 20 тыс. — шуметь не надо
        db.upsert("hist_ad_campaign_day", [{"shop": "M1", "date_msk": day(12), "campaign_id": "9", "expense": 15000}])
        adalert.rebuild("M1", today=day(12))
        self.assertFalse([a for a in adalert.active(today=day(12)) if a["kind"] == "campaign"])
        config.save_settings({"ads_alert_min_rub": 5000})
        adalert.rebuild("M1", today=day(12))
        c = [a for a in adalert.active(today=day(12)) if a["kind"] == "campaign"]
        self.assertEqual(len(c), 1)
        self.assertIn("кампания «Смешанная»", c[0]["text"])

    def test_new_batch_does_not_alert(self):
        # новая группа: расход только 2 дня — обычного дня ещё нет
        db.upsert("hist_ad_campaign_day", [{"shop": "M1", "date_msk": day(i), "campaign_id": "7", "expense": e}
                                           for i, e in ((10, 1000), (11, 50000), (12, 150000))])
        self.assertEqual(adalert.rebuild("M1", today=day(12)), 0)

    def test_dismiss_everywhere_and_export(self):
        self.fill()
        adalert.remember_ui("https://kucha.example:10000/")
        adalert.rebuild("M1", today=day(12))
        path = os.path.join(config.DATA_DIR, adalert.ALERTS_FILE)
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["ui_url"], "https://kucha.example:10000")
        # active() без today смотрит на настоящую дату — проверяем по таблице
        ids = ["M1|%s|g:6сд" % day(12)]
        adalert.dismiss({"ids": ids})
        r = db.rows("SELECT dismissed_at FROM ads_alert WHERE subject='g:6сд' AND date_msk=?", (day(12),))
        self.assertTrue(r[0]["dismissed_at"])
        # пересчёт днём (расход ещё вырос) не возвращает скрытое
        db.upsert("hist_ad_campaign_day", [{"shop": "M1", "date_msk": day(12), "campaign_id": "6", "expense": 260000}])
        adalert.rebuild("M1", today=day(12))
        r = db.rows("SELECT dismissed_at, expense FROM ads_alert WHERE subject='g:6сд' AND date_msk=?", (day(12),))
        self.assertTrue(r[0]["dismissed_at"])
        self.assertEqual(r[0]["expense"], 260000)
        self.assertNotIn(ids[0], [a["id"] for a in adalert.active(today=day(12))])

    def test_day_finished_below_threshold_is_removed(self):
        self.fill()
        adalert.rebuild("M1", today=day(12))
        # утром Озон досчитал вчера меньше — уведомление за вчера уходит
        db.upsert("hist_ad_campaign_day", [{"shop": "M1", "date_msk": day(11), "campaign_id": "6", "expense": 80000}])
        adalert.rebuild("M1", today=day(12))
        self.assertFalse([a for a in adalert.active(today=day(12)) if a["date"] == day(11) and a["kind"] == "group"])

    def test_today_collector_every_slot(self):
        self.add_shops(1, perf=True)
        shops.set_caps("M1", {"seller": True, "ads": True, "ads_cpc": True, "ads_cpo": True})
        r = runner.run("M1", "ads_today", opener=MockOzon(), sleep=lambda s: None)
        self.assertEqual(r["status"], "ok", r["summary"])
        today = config.now_msk().date().isoformat()
        self.assertTrue(db.rows("SELECT 1 FROM hist_ad_campaign_day WHERE shop='M1' AND date_msk=?", (today,)))
        self.assertTrue(db.rows("SELECT 1 FROM snap_ad_spend WHERE shop='M1' AND date_msk=?", (today,)))
        from ozondata import collectors
        self.assertIn("ads_today", [c.name for c in collectors.select("all", "prices")])
        self.assertTrue(os.path.exists(os.path.join(config.DATA_DIR, adalert.ALERTS_FILE)))


class ByHourTest(DataTest):
    """С 1.14.0: сегодня — расход к этому часу против прошлых дней к тому же часу (по снимкам snap_ad_spend)."""

    def fill(self, today_by_15, snaps_days=7):
        hist, snaps = [], []
        for i in range(8):
            d = day(i)
            full = 72000 if i < 7 else today_by_15
            hist.append({"shop": "M1", "date_msk": d, "campaign_id": "6", "title": "6 сд", "expense": full})
            if i < 7 - snaps_days:
                continue
            # обычный день: к 15:00 потрачено 30% суток (ночью реклама почти не тратит)
            for m, share in ((180, 0.02), (360, 0.05), (540, 0.1), (720, 0.2), (900, 0.3), (1080, 0.5), (1260, 0.8)):
                if i == 7 and m > 900:
                    break
                v = today_by_15 if i == 7 and m == 900 else full * share if i < 7 else 72000 * share
                snaps.append({"shop": "M1", "snapshot_at": "%sT%02d:00:00Z" % (d, m // 60), "date_msk": d,
                              "minute": m, "campaign_id": "6", "expense": v})
        db.upsert("hist_ad_campaign_day", hist)
        db.upsert("snap_ad_spend", snaps)
        db.upsert("snap_ad_bid", [{"shop": "M1", "date_msk": day(7), "snapshot_at": "x", "campaign_id": "6",
                                   "sku": 1, "payment": "CPC"}])
        db.upsert("sku_groups", [{"shop": "M1", "sku": 1, "group_key": "6сд", "group_name": "6 сд"}])

    def test_spike_by_this_hour(self):
        # к 15:00 потрачено 60 тыс.: меньше целого обычного дня (72 тыс.), но к этому часу обычно 21,6 тыс. — ×2,8
        self.fill(60000)
        adalert.rebuild("M1", today=day(7))
        g = [a for a in adalert.active(today=day(7)) if a["kind"] == "group"]
        self.assertEqual(len(g), 1)
        self.assertAlmostEqual(g[0]["baseline"], 21600)
        self.assertIn("сегодня к 15:00", g[0]["text"])
        self.assertIn("обычно к этому часу 22 тыс. ₽", g[0]["text"])

    def test_normal_pace_no_alert(self):
        self.fill(25000)          # к 15:00 обычно 21,6 тыс. — ×1,16, не скачок
        self.assertEqual(adalert.rebuild("M1", today=day(7)), 0)

    def test_between_snapshots_and_fallback(self):
        s = {"days": {"d": 1000}, "snaps": {"d": {(540, "a"): 100, (720, "b"): 300, (1260, "c"): 900}}}
        self.assertAlmostEqual(adalert.spent_by(s, "d", 630, True), 200)
        self.assertAlmostEqual(adalert.spent_by(s, "d", 1350, True), 950)      # к итогу дня в 24:00
        self.assertIsNone(adalert.spent_by(s, "d", 1350, False))                # день не закончился
        self.assertIsNone(adalert.spent_by(s, "d", 1000, True))                 # между снимками 9 ч — не знаем
        # снимков прошлых дней мало — как раньше, с целым обычным днём
        self.fill(160000, snaps_days=1)
        adalert.rebuild("M1", today=day(7))
        g = [a for a in adalert.active(today=day(7)) if a["kind"] == "group"]
        self.assertIn("обычно 72 тыс. ₽ в день", g[0]["text"])
