"""Исследование скидки (ozondata/study.py) на данных с известным ответом: скрипт должен найти заложенное и не
найти того, чего нет."""
import contextlib
import io
import json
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


def fill2(seed=1, groups=26, effect=4.0):
    """Партии для второй части. Заложено: расход «за клик» ×2,5 даёт +effect п. п. со 2-го по 9-й день; всплеск спроса
    (показы, заказы, расход «за заказ») не даёт ничего; комиссия ведёт общую волну с задержкой в неделю; SKU вдвое
    дороже — скидка на 3 п. п. выше."""
    rnd, n = random.Random(seed), 0
    prod, items, posts, mart, grp, bat = [], [], [], [], [], []
    db.upsert("dim_category", [{"description_category_id": 1, "type_id": 1, "type_name": "Карта памяти",
                                "category_name": "x"}])
    fee = {s: [40.0] for s in "ab"}
    for s in fee:
        for w in range(DAYS // 7 + 3):
            fee[s].append(max(30, min(55, fee[s][-1] + rnd.choice((-3, 0, 0, 3)))))
    for si, s in enumerate("ab"):
        for g in range(groups):
            st, gk = rnd.randrange(0, DAYS - 40), "%s%d" % (s, g)
            bat.append({"shop": s, "group_key": gk, "start_date": study.iso(T0 + st), "first_sale_date": study.iso(T0 + st),
                        "first_price": 1000})
            ads, dem = set(), set()
            for a in range(8, 45):
                if rnd.random() < .04:
                    ads |= set(range(a, a + 5))
                if rnd.random() < .06:
                    dem |= set(range(a, a + 3))
            hot = {a + k for a in ads if a - 1 not in ads for k in range(2, 10)}
            wob = [rnd.gauss(0, 1.2) for _ in range(60)]
            for j, price in enumerate((400.0, 800.0, 1600.0)):
                k = 100000 * (si + 1) + g * 10 + j
                prod.append({"shop": s, "product_id": k, "sku": k, "name": "x", "description_category_id": 1, "type_id": 1})
                grp.append({"shop": s, "sku": k, "group_key": gk})
                for a in range(45):
                    t = st + a
                    if t >= DAYS:
                        break
                    w = (T0 + t) // 7 - T0 // 7
                    disc = (20 if a < 2 else 30) + 1.0 * (fee[s][max(0, w - 1)] - 40) + 3 * (j - 1) + wob[a] + \
                        effect * (a in hot) + rnd.gauss(0, .8)
                    q = (8 if a in dem else 4) + rnd.randint(0, 2)
                    for _ in range(q):
                        n += 1
                        items.append({"shop": s, "scheme": "FBO", "posting_number": "p%d" % n, "sku": k,
                                      "date_msk": study.iso(T0 + t), "quantity": 1, "price": price, "status": "delivered",
                                      "customer_price": round(price * (1 - (disc + rnd.gauss(0, 1)) / 100), 2),
                                      "commission_percent": fee[s][w]})
                        posts.append({"shop": s, "scheme": "FBO", "posting_number": "p%d" % n, "is_ozon_bank": 0,
                                      "is_premium": 0, "cluster_from": "A", "cluster_to": rnd.choice("AB")})
                    cpc = 200 * (2.5 if a in ads else 1) * rnd.uniform(.9, 1.1)
                    cpo = 20.0 * q
                    mart.append({"shop": s, "sku": k, "date_msk": study.iso(T0 + t), "ads_expense_cpc": cpc,
                                 "ads_expense_cpo": cpo, "ads_expense": cpc + cpo, "ads_views": cpc * 5, "ads_clicks": cpc / 5,
                                 "hits_view": cpc * 5 + 2000 * (2.2 if a in dem else 1) * rnd.uniform(.9, 1.1),
                                 "conv_tocart": rnd.uniform(4, 6), "orders_all_qty": q})
    for t, r in (("dim_product", prod), ("hist_posting_item", items), ("hist_posting", posts), ("mart_daily_sku", mart),
                 ("sku_groups", grp), ("discount_batch", bat)):
        for i in range(0, len(r), 5000):
            db.upsert(t, r[i:i + 5000])


class Study2(DataTest):
    def test_known_answer(self):
        fill2()
        db.close_all()
        D = study.Data(config.DB_PATH, TODAY)
        adj = study.adjusted(D, D.disc, study.Curve(D, D.disc))
        ll = {x[0]: x for x in study.lead_lag(study.waves(D, adj), random.Random(1))}
        self.assertEqual(ll["Комиссия Озона, %"][2], 1)                     # комиссия раньше скидки на неделю
        self.assertGreater(ll["Комиссия Озона, %"][1][1][0], .5)
        self.assertLess(ll["Комиссия Озона, %"][3], .02)
        clean, _ = study.without_waves(D, adj)
        res = study.study(D, clean, study.ad_dates(D), study.AD_FACTORS)
        real = {f[1]: r for ok, b, rows in res if ok and b for f, r in rows}
        for k in ("s", "alone", "hold"):
            self.assertEqual(study.verdict(real[k])[0], "yes", k)
            self.assertAlmostEqual(real[k][4, 7]["eff"], 4, delta=1.2)
        self.assertNotIn(study.verdict(real["demand"])[0], ("yes", "before"))   # спрос — не причина
        self.assertNotIn(study.verdict(real["cpo"])[0], ("yes", "before"))
        t = study.together(D, clean, True)
        c = {x[0]: x[1:] for x in t["coef"]}
        self.assertGreater(c["Расход «за клик» ×2"][1], 1)                  # нижняя граница выше нуля
        self.assertLess(c["Показы без рекламы ×2"][1], 0.5)
        self.assertLess(abs(c["Показы без рекламы ×2"][0]), 1)
        z = {x[0]: x[1:] for x in study.together(D, clean, True, True)["coef"]}
        self.assertLess(abs(z["Расход «за клик» ×2"][0]), 1)                # до рекламы скидка не менялась
        self.assertAlmostEqual(study.within_group(D)[0], 3, delta=.3)
        self.assertAlmostEqual(study.bands(D)["slope"][0], 3, delta=.5)

    def test_report(self):
        fill2(groups=8)
        db.close_all()
        with contextlib.redirect_stdout(io.StringIO()) as o:
            self.assertEqual(study.main(["--db", config.DB_PATH, "--part", "2"]), 0)
        for i in range(1, 5):
            self.assertIn("\n## %d. " % i, o.getvalue())
        z = [x for x in os.listdir(config.EXPORT_DIR) if x.startswith("discount_study2_")]
        self.assertEqual(len(z), 1)

    def test_index_ignores_mix(self):
        """Уровень не меняется, дорогие по скидке товары приходят позже — индекс должен остаться ровным."""
        pts = [("a", t, 30, 1) for t in range(10)] + [("b", t, 50, 1) for t in range(6, 10)]
        self.assertLess(max(study.index(pts)[0].values()) - min(study.index(pts)[0].values()), .01)


def fill3(seed=1, real=8.0):
    """Партии для третьей части. «Сильная» даёт +real п. п. (в день смешанных заказов — только своим), «Пустая» — ничего;
    «Округление» не акция."""
    rnd, n, items, posts, prod, grp, bat = random.Random(seed), 0, [], [], [], [], []
    db.upsert("dim_category", [{"description_category_id": 1, "type_id": 1, "type_name": "Карта памяти",
                                "category_name": "x"}])
    for g in range(24):
        s, st, k = "ab"[g % 2], rnd.randrange(0, DAYS - 40), 1000 + g
        prod.append({"shop": s, "product_id": k, "sku": k, "name": "x", "description_category_id": 1, "type_id": 1})
        grp.append({"shop": s, "sku": k, "group_key": "g%d" % g})
        bat.append({"shop": s, "group_key": "g%d" % g, "start_date": study.iso(T0 + st),
                    "first_sale_date": study.iso(T0 + st), "first_price": 1000})
        on = {"Сильная": rnd.random() < .5, "Пустая": rnd.random() < .5}
        for a in range(40):
            for x in on:
                if rnd.random() < .12:
                    on[x] = not on[x]
            part = rnd.random() < .2
            wob = rnd.gauss(0, 1)
            for i in range(6):
                acts = {x for x in on if on[x]}
                if part and i % 2:
                    acts ^= {"Сильная"}
                d = 40 + real * ("Сильная" in acts) + wob + rnd.gauss(0, 1)
                n += 1
                items.append({"shop": s, "scheme": "FBO", "posting_number": "p%d" % n, "sku": k, "price": 1000.0,
                              "date_msk": study.iso(T0 + st + a), "quantity": 1, "status": "delivered",
                              "customer_price": round(1000 * (1 - d / 100), 2),
                              "actions": json.dumps(["Округление"] + sorted(acts), ensure_ascii=False)})
                posts.append({"shop": s, "scheme": "FBO", "posting_number": "p%d" % n, "is_ozon_bank": 0, "is_premium": 0})
    for t, r in (("dim_product", prod), ("hist_posting_item", items), ("hist_posting", posts), ("sku_groups", grp),
                 ("discount_batch", bat)):
        db.upsert(t, r)


class Study3(DataTest):
    def test_known_answer(self):
        fill3()
        db.close_all()
        D = study.Data(config.DB_PATH, TODAY)
        adj, sh = study.adjusted(D, D.disc, study.Curve(D, D.disc)), study.action_shares(D)
        names = ["Сильная", "Пустая"]
        self.assertEqual({a for c in D.acts.values() for a in c}, set(names))
        mixed = study.weighted(study.order_spread(D)[1]["Сильная"], random.Random(1))
        self.assertAlmostEqual(mixed[0], 8, delta=.5)
        ch = study.action_changes(D, adj, sh, names)
        self.assertGreater(ch["Сильная", 1][0][0], 5)
        self.assertLess(ch["Сильная", -1][0][0], -5)
        for by_week in (False, True):
            m = study.action_model(adj, sh, names, by_week)
            self.assertAlmostEqual(m["coef"]["Сильная"][0], 8, delta=1.5)
            self.assertLess(abs(m["coef"]["Пустая"][0]), 1)
        al = study.alike(D, adj, sh, random.Random(1))
        for w in ("в один день", "через 30 дней"):
            self.assertLess(al[w, "разные магазины", "тот же набор акций"][1] + 1,
                            al[w, "разные магазины", "другой набор акций"][1])

    def test_report(self):
        for fill_ in (fill3, lambda: fill2(groups=4)):             # со списком акций и совсем без него
            fill_()
            db.close_all()
            with contextlib.redirect_stdout(io.StringIO()) as o:
                self.assertEqual(study.main(["--db", config.DB_PATH, "--part", "3", "--no-save"]), 0)
            self.assertIn("\n## 6. ", o.getvalue())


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
