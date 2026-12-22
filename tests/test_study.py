"""Исследование скидки (ozondata/study.py) на данных с известным ответом: скрипт должен найти заложенное и не
найти того, чего нет."""
import contextlib
import io
import os
import random
import re
import zipfile
from datetime import date
from unittest import mock

from tests.base import DataTest
from ozondata import config, db, study

T0, DAYS, TODAY = date(2026, 5, 1).toordinal(), 200, date(2026, 5, 1).toordinal() + 200


def fill(seed=1, hold_price=False, perms=24, groups=10):
    """Два магазина. Заложено: акция даёт +5 п. п. со следующего дня; реклама не даёт ничего; показы растут ПОСЛЕ
    скидки; скидка партии 15 % в дни 0–1, 28 % в дни 2–4, затем падает; дешёвый старт партии — выше скидка."""
    rnd = random.Random(seed)
    prod, items, posts, mart, det, prices, grp, bat = [], [], [], [], [], [], [], []
    db.upsert("dim_category", [
        {"description_category_id": 1, "type_id": 1, "type_name": "Карта памяти", "category_name": "x"},
        {"description_category_id": 1, "type_id": 2, "type_name": "Камера", "category_name": "x"}])
    n = 0

    def sale(s, k, d, price, disc):
        nonlocal n
        for _ in range(rnd.randint(4, 8)):
            n += 1
            bank = rnd.random() < .5
            paid = price * (1 - (disc + 3 * bank + rnd.gauss(0, 1)) / 100)
            items.append({"shop": s, "scheme": "FBO", "posting_number": "p%d" % n, "sku": k, "date_msk": study.iso(d),
                          "quantity": 1, "price": price, "customer_price": round(paid, 2), "status": "delivered",
                          "commission_percent": 40})
            posts.append({"shop": s, "scheme": "FBO", "posting_number": "p%d" % n, "is_ozon_bank": int(bank),
                          "is_premium": 0})

    for si, s in enumerate(("a", "b")):
        common, x = [], 0.0
        for _ in range(DAYS):
            x = .7 * x + rnd.gauss(0, 1.5)
            common.append(x)
        for i in range(perms):
            k = 1000 * (si + 1) + i
            prod.append({"shop": s, "product_id": k, "sku": k, "name": "Камера с картой памяти",
                         "description_category_id": 1, "type_id": 2})
            price0, price, act, ads, on = 1000.0, 1000.0, False, 0.0, -1
            disc = [0.0] * DAYS
            for t in range(DAYS):
                if rnd.random() < .02:
                    price = price0 * rnd.choice((.9, 1, 1.1))
                if rnd.random() < .035:
                    act, on = not act, t
                eff = 5 if (act and t > on) or (not act and t == on) else 0
                ads = 300.0 if rnd.random() < .05 else 100.0
                base = 25 + common[t] + eff + rnd.gauss(0, .7)
                disc[t] = 100 * (1 - price0 * (1 - base / 100) / price) if hold_price else base
                sale(s, k, T0 + t, price, disc[t])
                views = 1000 * (2 if t > 1 and disc[t - 1] - disc[t - 2] > 3.5 else 1)
                mart.append({"shop": s, "sku": k, "date_msk": study.iso(T0 + t), "seller_price_eod": price,
                             "ozon_actions": int(act), "ads_expense": ads, "hits_view": views})
                if t >= DAYS - 12:
                    for h in range(0, 24, 3):
                        slot = "%sT%02d:00" % (study.iso(T0 + t), h)
                        v = disc[t] if h >= 12 else disc[t - 1]      # Озон меняет скидку в полдень
                        det.append({"shop": s, "slot": slot, "sku": k, "customer_price": price * (1 - v / 100),
                                    "price": price, "ozon_discount_percent": round(v)})
                        prices.append({"shop": s, "slot": slot, "product_id": k, "sku": k, "price": price,
                                       "marketing_seller_price": price, "date_msk": study.iso(T0 + t)})
        for g in range(groups):
            st, ratio = 5 + g * 16, rnd.choice((.7, .8, .9))
            gk = "%s-g%d" % (s, g)
            bat.append({"shop": s, "group_key": gk, "start_date": study.iso(T0 + st),
                        "first_sale_date": study.iso(T0 + st - 1), "first_price": 1000})
            for j in range(3):
                k = 100000 * (si + 1) + g * 10 + j
                prod.append({"shop": s, "product_id": k, "sku": k, "name": "x", "description_category_id": 1, "type_id": 1})
                grp.append({"shop": s, "sku": k, "group_key": gk})
                for a in range(0, 25):
                    if st + a < DAYS:
                        c = 15 if a < 2 else 28 if a < 5 else 28 - (a - 4) * .6
                        sale(s, k, T0 + st + a, 1000 * ratio, c + (.8 - ratio) * 40 + rnd.gauss(0, 1))
    for t, r in (("dim_product", prod), ("hist_posting_item", items), ("hist_posting", posts), ("mart_daily_sku", mart),
                 ("snap_price_details", det), ("snap_price", prices), ("sku_groups", grp), ("discount_batch", bat)):
        for i in range(0, len(r), 5000):
            db.upsert(t, r[i:i + 5000])


class Study(DataTest):
    def load(self, **kw):
        fill(**kw)
        db.close_all()
        return study.Data(config.DB_PATH, TODAY)

    def test_known_answer(self):
        D = self.load()
        self.assertFalse(D.kind["a", 1000])             # «Камера с картой памяти» — не партия
        self.assertTrue(D.kind["a", 100000])
        self.assertAlmostEqual(D.gap["bank"][0], 3, delta=.2)
        self.assertAlmostEqual(D.gap["premium"][0], 0, delta=.2)
        curve = study.Curve(D, D.disc)
        adj = study.adjusted(D, D.disc, curve)
        dates = {f[0]: study.factor_dates(D, f) for f in study.FACTORS}
        res = {(ok, b): {f[0]: r for f, r in rows} for ok, b, rows in study.study(D, adj, dates)}
        real, fake = res[True, False], res[False, False]
        r = real["Вошёл в акцию Озона (снимки)"]
        self.assertEqual(study.verdict(r)[0], "yes")
        self.assertAlmostEqual(r[1, 3]["eff"], 5, delta=.8)
        self.assertAlmostEqual(r[0, 0]["eff"], 0, delta=.8)     # задержка в день видна
        self.assertAlmostEqual(real["Вышел из акций Озона (снимки)"][1, 3]["eff"], -5, delta=.8)
        self.assertEqual(study.verdict(real["Расход на рекламу ↑ в 1,5 раза"])[0], "no")
        # показы выросли вслед за скидкой — это не причина
        self.assertEqual(study.verdict(real["Показы ↑ в 1,5 раза"])[0], "before")
        self.assertLessEqual(sum(study.verdict(x)[0] in ("yes", "before") for x in fake.values()), 1)
        p = study.passthrough(D, curve)[False, "up", (1, 3)]
        self.assertAlmostEqual(p[0], 1, delta=.15)
        v = study.variance(D, adj, False, 10)["shares"]
        self.assertGreater(v["type"][0], 25)            # общий фон (тип в магазине один — от магазина не отделить)
        self.assertLess(v["all"][0], 15)                # у магазинов он разный
        t = study.timing(D)
        self.assertEqual(t["hours"].most_common(1)[0][0], 12)
        bs = study.batches(D)
        self.assertTrue(all(b["d24"] > b["d01"] + 5 for b in bs))
        f = {x[0]: x for x in study.batch_factors(bs, random.Random(1))}["Цена на старте к цене первой продажи"]
        self.assertLess(f[2], -.7)
        self.assertLess(f[4], .1)

    def test_price_held(self):
        D = self.load(hold_price=True, groups=2)
        p = study.passthrough(D, study.Curve(D, D.disc))
        self.assertAlmostEqual(p[False, "up", (1, 3)][0], 0, delta=.15)
        self.assertAlmostEqual(p[False, "down", (1, 3)][0], 0, delta=.15)

    def test_report(self):
        fill(perms=8, groups=4)
        db.close_all()
        before = os.path.getmtime(config.DB_PATH)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(study.main(["--db", config.DB_PATH]), 0)
        self.assertEqual(os.path.getmtime(config.DB_PATH), before)          # база не менялась
        z = [x for x in os.listdir(config.EXPORT_DIR) if x.startswith("discount_study_")]
        self.assertEqual(len(z), 1)
        text = zipfile.ZipFile(os.path.join(config.EXPORT_DIR, z[0])).read("discount_study.md").decode("utf-8")
        for i in range(1, 8):
            self.assertIn("\n## %d. " % i, text)
        self.assertIsNone(re.search(r"\b100000\b|a-g1", text))              # ни SKU, ни названий групп

    def test_empty_and_missing(self):
        db.connect()
        db.close_all()
        self.assertEqual(study.main(["--db", config.DB_PATH, "--no-save"]), 1)
        self.assertEqual(study.main(["--db", os.path.join(self.dir, "нет.db")]), 2)

    def test_crash_is_saved(self):
        """Сбой расчёта тоже попадает в архив — иначе в «Выгрузках» пусто и непонятно почему."""
        fill(perms=2, groups=1)
        db.close_all()
        with mock.patch.object(study, "report", side_effect=ValueError("проверка")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(study.main(["--db", config.DB_PATH]), 1)
        z = [x for x in os.listdir(config.EXPORT_DIR) if x.startswith("discount_study_")]
        text = zipfile.ZipFile(os.path.join(config.EXPORT_DIR, z[0])).read("discount_study.md").decode("utf-8")
        self.assertIn("ValueError: проверка", text)

    def test_detect(self):
        s = {d: 0 for d in range(10)}
        s.update({10: 5, 11: 5})
        self.assertEqual(study.detect(s, "on", 0, False), [10])
        self.assertEqual(study.detect(s, "on", 0, True), [10])
        del s[9]
        self.assertEqual(study.detect(s, "on", 0, False), [])               # пропуск — не ноль
        self.assertEqual(study.detect({1: 100, 2: 104, 3: 104, 4: 90}, "up", .03, False), [2])
        self.assertEqual(study.detect({1: 100, 2: 104, 3: 104, 4: 90}, "down", .03, False), [4])

    def test_bh(self):
        self.assertEqual([round(x, 3) if x else x for x in study.bh([.01, None, .04, .03])], [.03, None, .04, .04])
