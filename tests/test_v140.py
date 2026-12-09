"""1.5.0: старт партии по акции Озона, акции и состав заказов в витрине, стратегии цен, вопросы, реклама по типам,
наличие конкурентов WB, эксперименты, часовой пояс заказов, отчёт об оплате покупателя."""
from datetime import date, timedelta

from tests.base import DataTest
from ozondata import competitors, config, db, discount, events, mart, paycheck, probe, runner, shops
from ozondata.collectors import actions, fbo_report, orders, pricing, questions
from ozondata.mock import MockOzon, question

NOSLEEP = lambda s: None  # noqa: E731
D0 = date(2026, 11, 1)


def day(n):
    return (D0 + timedelta(days=n)).isoformat()


def item(n, sku, pn, price=1000, cp=850, q=1, acts=None, status="delivered", hour=10, order=None):
    return {"shop": "M1", "scheme": "FBO", "posting_number": pn, "order_number": order or pn, "sku": sku,
            "created_at": "%sT%02d:00:00Z" % (day(n), hour - 3), "date_msk": day(n), "status": status,
            "quantity": q, "price": price, "customer_price": cp, "actions": acts}


def mart_row(sku, d):
    r = db.rows("SELECT * FROM mart_daily_sku WHERE shop='M1' AND sku=? AND date_msk=?", (sku, d))
    return r[0] if r else None


class ActionStartTest(DataTest):
    """День 0 по акции Озона: правило, предпродажа, новые SKU, запасной вариант по снимкам."""

    def setUp(self):
        super().setUp()
        db.upsert("sku_groups", [{"shop": "M1", "sku": s, "group_key": "G", "source": "auto"} for s in (1, 2, 3)])

    def orders(self, rows):
        db.upsert("hist_posting_item", rows)
        discount.rebuild("M1")
        return db.rows("SELECT * FROM discount_batch WHERE group_key='G'")[0]

    def test_action_rule_and_presale(self):
        rows = []
        for n in range(12):
            # дни 0–4 по завышенной цене без акций; с 5-го — 2 из 3 штук с акцией Озона
            for k, sku in enumerate((1, 1, 2)):
                acts = '["Скидка Ozon"]' if n >= 5 and k < 2 else None
                rows.append(item(n, sku, "P%d-%d" % (n, k), price=1500 if n < 5 else 1000, acts=acts))
        b = self.orders(rows)
        self.assertEqual((b["start_date"], b["start_rule"], b["action_start_date"], b["presale_days"]),
                         (day(5), "action", day(5), 5))
        self.assertEqual(b["start_price"], 1000)
        c = {r["day_n"]: r for r in db.rows("SELECT * FROM discount_curve WHERE level='group' AND item='G'")}
        self.assertIn(-5, c)          # кривая — от нового старта: дни предпродажи отрицательные
        self.assertEqual(c[0]["date_msk"], day(5))

    def test_rule_order_and_setting(self):
        rows = []
        for n in range(10):
            # на 3-й день цена упала на 30 % (drop), а акция — с 6-го дня
            acts = '["Акция"]' if n >= 6 else None
            rows.append(item(n, 1, "P%d" % n, price=1000 if n < 3 else 700, acts=acts))
        b = self.orders(rows)
        self.assertEqual((b["start_date"], b["start_rule"]), (day(6), "action"))       # action раньше drop
        config.save_settings({"start_rule": "drop"})
        discount.rebuild("M1")
        b = db.rows("SELECT * FROM discount_batch")[0]
        self.assertEqual((b["start_date"], b["start_rule"], b["action_start_date"]), (day(3), "drop", None))
        config.save_settings({"start_rule": "action", "launch_dates": {"M1|G": day(1)}})
        discount.rebuild("M1")
        b = db.rows("SELECT * FROM discount_batch")[0]
        self.assertEqual((b["start_date"], b["start_rule"], b["action_start_date"]), (day(1), "manual", day(6)))
        self.assertEqual(config.save_settings({"start_rule": "x"})["start_rule"], "action")

    def test_new_sku_does_not_move_start(self):
        rows = [item(n, 1, "A%d" % n, acts='["Акция"]') for n in range(30)]
        b0 = self.orders(rows)
        self.assertEqual((b0["start_date"], b0["start_rule"]), (day(0), "action"))
        # через 20 дней в группу добавили новый цвет: продаётся без акции, потом цена падает на 30 %
        new = [item(n, 3, "N%d" % n, price=2000 if n < 25 else 1400, cp=1200) for n in range(20, 30)]
        b = self.orders(new)
        self.assertEqual((b["start_date"], b["start_rule"], b["skus"]), (day(0), "action", 2))
        # и для правила drop: основной SKU без снижения — новый SKU со снижением старт не двигает
        db.connect().execute("DELETE FROM hist_posting_item")
        b = self.orders([item(n, 1, "A%d" % n) for n in range(30)] + new)
        self.assertEqual((b["start_date"], b["start_rule"]), (day(0), "first_sale"))
        self.assertTrue(db.rows("SELECT 1 FROM discount_curve WHERE level='sku' AND item='3'"))   # в кривой есть

    def test_snapshot_fallback(self):
        # по заказам акций не видно (поле пустое), снимки акций собирались ещё до первой продажи
        db.upsert("snap_action", [{"shop": "M1", "date_msk": day(-3), "action_id": 1, "title": "A"}])
        db.upsert("snap_action_product", [{"shop": "M1", "date_msk": day(n), "action_id": 1, "product_id": 10,
                                           "sku": 1} for n in (4, 5, 6)])
        b = self.orders([item(n, 1, "P%d" % n) for n in range(10)])
        self.assertEqual((b["start_date"], b["start_rule"], b["action_start_date"], b["presale_days"]),
                         (day(4), "action", day(4), 4))

    def test_snapshot_fallback_needs_history(self):
        # снимки начались позже первой продажи и товар в акции с первого снимка — когда вошёл, неизвестно
        db.upsert("snap_action", [{"shop": "M1", "date_msk": day(4), "action_id": 1, "title": "A"}])
        db.upsert("snap_action_product", [{"shop": "M1", "date_msk": day(4), "action_id": 1, "product_id": 10, "sku": 1}])
        b = self.orders([item(n, 1, "P%d" % n) for n in range(10)])
        self.assertEqual(b["start_rule"], "first_sale")


class MartV140Test(DataTest):
    def setUp(self):
        super().setUp()
        db.upsert("dim_sku", [{"shop": "M1", "sku": 1, "product_id": 10, "offer_id": "A"},
                              {"shop": "M1", "sku": 2, "product_id": 20, "offer_id": "B"}])
        db.upsert("dim_product", [{"shop": "M1", "product_id": 10, "sku": 1, "created_at": "%sT22:00:00Z" % day(-3)},
                                  {"shop": "M1", "product_id": 20, "sku": 2}])

    def test_actions_columns(self):
        db.upsert("snap_price", [{"shop": "M1", "slot": day(n) + "T06:00", "date_msk": day(n), "product_id": p, "sku": s,
                                  "snapshot_at": day(n) + "T03:00:00Z"} for n in range(6) for p, s in ((10, 1), (20, 2))])
        db.upsert("snap_action", [{"shop": "M1", "date_msk": day(n), "action_id": a, "title": t, "action_type": tp}
                                  for n in range(6) for a, t, tp in ((1, "Распродажа", "DISCOUNT"),
                                                                     (2, "Эластичный бустинг", "X"))])
        sp = []
        for n in (0, 1, 2, 4, 5):          # в день 3 товар 1 из акции выходил
            sp.append({"shop": "M1", "date_msk": day(n), "action_id": 1, "product_id": 10, "sku": 1, "current_boost": 5})
        sp.append({"shop": "M1", "date_msk": day(5), "action_id": 2, "product_id": 10, "sku": 1, "current_boost": 12})
        sp.append({"shop": "M1", "date_msk": day(2), "action_id": 1, "product_id": 20, "sku": 2, "current_boost": 3,
                   "price_min_elastic": 700})
        db.upsert("snap_action_product", sp)
        mart.rebuild("M1", day(0), day(6))
        got = {n: mart_row(1, day(n)) for n in range(6)}
        self.assertEqual([got[n]["action_days"] for n in range(6)], [1, 2, 3, 0, 1, 2])
        self.assertEqual((got[5]["boost_max"], got[5]["elastic_boost"]), (12, 1))
        self.assertEqual((got[4]["boost_max"], got[4]["elastic_boost"]), (5, 0))
        self.assertEqual(got[3]["boost_max"], None)
        self.assertEqual(mart_row(2, day(2))["elastic_boost"], 1)      # по границам цены эластичного бустинга
        self.assertEqual(mart_row(2, day(3))["action_days"], 0)
        # день без снимка акций (программа была выключена) серию не обрывает
        db.connect().execute("DELETE FROM snap_action WHERE date_msk=?", (day(4),))
        db.connect().execute("DELETE FROM snap_action_product WHERE date_msk=? OR date_msk=?", (day(4), day(3)))
        db.connect().execute("DELETE FROM snap_action WHERE date_msk=?", (day(3),))
        db.connect().execute("DELETE FROM mart_daily_sku")
        mart.rebuild("M1", day(0), day(6))
        self.assertEqual(mart_row(1, day(5))["action_days"], 6)
        self.assertIsNone(mart_row(1, day(4)) and mart_row(1, day(4))["action_days"])

    def test_orders_columns(self):
        db.upsert("hist_posting_item", [
            item(0, 1, "P1", acts='["Акция"]', order="O1"), item(0, 2, "P2", order="O1"),       # корзина из 2 SKU
            item(0, 1, "P3", q=2, cp=None, order="O3"),                                        # 2 шт одного SKU
            item(0, 1, "P4", status="cancelled", acts='["Акция"]'),
            item(1, 1, "P5", cp=None)])
        db.upsert("hist_posting", [{"shop": "M1", "posting_number": p, "order_number": o, "items": i, "cluster_to": c,
                                    "date_msk": d, "scheme": "FBO"} for p, o, i, c, d in (
            ("P1", "O1", 1, "Москва", day(0)), ("P2", "O1", 1, "Казань", day(0)), ("P3", "O3", 2, "Москва", day(0)),
            ("P4", "P4", 1, "Москва", day(0)), ("P5", "P5", 1, "Казань", day(1)))])
        mart.rebuild("M1", day(0), day(1))
        r = mart_row(1, day(0))
        self.assertEqual(r["action_units_share"], 50.0)        # 2 из 4 шт (включая отменённую)
        self.assertEqual(r["paid_known_share"], round(1 / 3 * 100, 2))   # без отмен: 3 шт, цена известна у 1
        self.assertEqual(r["multi_item_share"], 75.0)          # P1 (корзина из 2 SKU) + P3 (2 шт) = 3 из 4
        self.assertEqual(r["clusters_to_count"], 1)
        self.assertIsNone(r["top_cluster_share"])              # прошлых 28 дней нет
        r1 = mart_row(1, day(1))
        self.assertEqual((r1["clusters_to_count"], r1["top_cluster_share"], r1["paid_known_share"]), (1, 0.0, 0.0))
        self.assertEqual(mart_row(2, day(0))["multi_item_share"], 100.0)

    def test_no_future_leak(self):
        """Значения дня не меняются, когда появляются данные следующих дней."""
        db.upsert("hist_posting_item", [item(0, 1, "P1", acts='["A"]'), item(1, 1, "P2")])
        db.upsert("hist_posting", [{"shop": "M1", "posting_number": p, "order_number": p, "items": 1, "cluster_to": c,
                                    "date_msk": d, "scheme": "FBO"} for p, c, d in (("P1", "Москва", day(0)),
                                                                                    ("P2", "Москва", day(1)))])
        db.upsert("hist_question", [{"shop": "M1", "question_id": "q1", "sku": 1, "date_msk": day(0)}])
        cols = ("action_units_share", "multi_item_share", "top_cluster_share", "clusters_to_count", "questions_total",
                "questions_new", "card_age_days", "in_stock_since")
        mart.rebuild("M1", day(0), day(1))
        before = {c: mart_row(1, day(1))[c] for c in cols}
        self.assertEqual((before["top_cluster_share"], before["card_age_days"], before["in_stock_since"]),
                         (100.0, 3, day(0)))
        db.upsert("hist_posting_item", [item(2, 1, "P3"), item(2, 1, "P4")])
        db.upsert("hist_posting", [{"shop": "M1", "posting_number": p, "order_number": p, "items": 3, "cluster_to": "Казань",
                                    "date_msk": day(2), "scheme": "FBO"} for p in ("P3", "P4")])
        db.upsert("hist_question", [{"shop": "M1", "question_id": "q2", "sku": 1, "date_msk": day(2)}])
        db.upsert("snap_stock_cluster", [{"shop": "M1", "date_msk": day(2), "sku": 1, "cluster_id": 1, "warehouse_id": 1,
                                          "available": 5}])
        mart.rebuild("M1", day(0), day(2))
        self.assertEqual({c: mart_row(1, day(1))[c] for c in cols}, before)

    def test_fin_points_card_stock_since(self):
        db.upsert("hist_accrual", [
            {"shop": "M1", "date_msk": day(3), "accrual_id": 1, "line": "p:1:bonus", "kind": "bonus", "sku": 1, "amount": 25},
            {"shop": "M1", "date_msk": day(3), "accrual_id": 2, "line": "p:1:bonus", "kind": "bonus", "sku": 1, "amount": -5},
            {"shop": "M1", "date_msk": day(3), "accrual_id": 2, "line": "p:1:coinvestment", "kind": "coinvestment",
             "sku": 1, "amount": 12}])
        db.upsert("snap_stock_cluster", [{"shop": "M1", "date_msk": day(2), "sku": 1, "cluster_id": 1, "warehouse_id": 1,
                                          "available": 3}])
        mart.rebuild("M1", day(0), day(3))
        r = mart_row(1, day(3))
        self.assertEqual((r["fin_points"], r["fin_partner"]), (20, 12))
        self.assertEqual(r["card_age_days"], 5)      # карточка создана day(-3) 22:00 UTC = day(-2) по Москве
        self.assertEqual(r["in_stock_since"], day(2))
        self.assertIsNone(mart_row(1, day(2))["fin_points"])

    def test_ads_by_type(self):
        db.upsert("ad_campaigns", [{"shop": "M1", "date_msk": day(0), "campaign_id": c, "adv_object_type": "SKU",
                                    "placement": p} for c, p in (("11", "PLACEMENT_TOP_PROMOTION"),
                                                                 ("12", "PLACEMENT_SEARCH_AND_CATEGORY"))])
        db.upsert("hist_ad_sku_day", [{"shop": "M1", "date_msk": day(1), "campaign_id": c, "sku": 1, "expense": e}
                                      for c, e in (("11", 100), ("12", 40))])
        db.upsert("hist_ad_cpo_order", [{"shop": "M1", "report": "all_sku", "order_key": "o1", "date_msk": day(1),
                                         "sku": 1, "expense": 30, "quantity": 1, "price": 900}])
        mart.rebuild("M1", day(0), day(1))
        r = mart_row(1, day(1))
        self.assertEqual((r["ads_expense_search"], r["ads_expense_banner"], r["ads_expense"]), (130, 40, 170))

    def test_competitor_stock_change_and_event(self):
        db.upsert("sku_groups", [{"shop": "M1", "sku": 1, "group_key": "G", "source": "manual"}])
        db.upsert("dim_competitor", [{"shop": "M1", "group_key": "G", "marketplace": "wb", "article": a, "active": 1}
                                     for a in ("100", "200", "300")])
        snaps = []
        for n, stock in ((0, {"100": 5, "200": 3}), (1, {"100": 0, "200": 3, "300": 9}), (3, {"100": 4, "200": 3, "300": 9})):
            for a, q in stock.items():
                snaps.append({"shop": "M1", "group_key": "G", "marketplace": "wb", "article": a,
                              "slot": day(n) + "T06:00", "date_msk": day(n), "price": 500 if q else None,
                              "in_stock": q, "status": "ok", "snapshot_at": day(n) + "T03:00:00Z"})
        db.upsert("snap_competitor_price", snaps)
        self.assertEqual(competitors.in_stock_change("M1", day(0), day(3)), {(("G"), day(1)): -1})
        db.upsert("snap_price", [{"shop": "M1", "slot": day(n) + "T06:00", "date_msk": day(n), "product_id": 10, "sku": 1,
                                  "snapshot_at": day(n) + "T03:00:00Z", "marketing_seller_price": 900} for n in range(4)])
        mart.rebuild("M1", day(0), day(3))
        self.assertEqual(mart_row(1, day(1))["comp_wb_in_stock_change"], -1)   # новый 300 не считается
        self.assertIsNone(mart_row(1, day(3))["comp_wb_in_stock_change"])      # вчера снимка не было
        events.rebuild("M1")
        ev = db.rows("SELECT * FROM events WHERE type='competitor_stock' ORDER BY date_msk")
        self.assertEqual([(e["date_msk"], e["new_value"], e["group_key"]) for e in ev],
                         [(day(1), "нет", "G"), (day(3), "в наличии", "G")])


class CollectorsV140Test(DataTest):
    def setUp(self):
        super().setUp()
        self.add_shops(1)

    def status(self, rep, name):
        return {x["collector"]: x for x in rep["items"]}[name]

    def test_pricing_strategy(self):
        oz = MockOzon()
        runner.run("M1", "products", opener=oz, sleep=NOSLEEP)
        rep = runner.run("M1", "pricing_strategy", opener=oz, sleep=NOSLEEP)
        self.assertEqual(self.status(rep, "pricing_strategy")["status"], "ok", rep["summary"])
        rows = {r["sku"]: r for r in db.rows("SELECT * FROM snap_pricing_strategy")}
        self.assertEqual(set(rows), {9001, 9003})
        self.assertEqual((rows[9001]["strategy_type"], rows[9001]["enabled"]), ("COMP_PRICE", 1))
        runner.run("M1", "pricing_strategy", opener=oz, sleep=NOSLEEP)
        self.assertEqual(len(db.rows("SELECT 1 FROM snap_pricing_strategy")), 2)       # без дублей
        today = config.now_msk().date().isoformat()
        db.upsert("snap_price", [{"shop": "M1", "slot": today + "T06:00", "date_msk": today, "product_id": p, "sku": s}
                                 for p, s in ((101, 9001), (102, 9002), (103, 9003))])
        mart.rebuild("M1", today, today)
        self.assertEqual(mart_row(9001, today)["pricing_strategy"], "COMP_PRICE: Ниже конкурентов")
        self.assertEqual(mart_row(9003, today)["pricing_strategy"], "none")      # стратегия выключена
        self.assertEqual(mart_row(9002, today)["pricing_strategy"], "none")

    def test_pricing_strategy_no_access(self):
        rep = runner.run("M1", "pricing_strategy", opener=MockOzon(fail={"/v1/pricing-strategy/list": 403}),
                         sleep=NOSLEEP)
        self.assertEqual(self.status(rep, "pricing_strategy")["status"], "skipped", rep["summary"])
        self.assertEqual(rep["status"], "ok")

    def test_questions(self):
        oz = MockOzon()
        oz.question_items += [question("x%d" % i, 9002, "%sT08:%02d:00Z" % (
            (config.now_utc().date() - timedelta(days=1)).isoformat(), i)) for i in range(120)]
        rep = runner.run("M1", "questions", opener=oz, sleep=NOSLEEP)
        self.assertEqual(self.status(rep, "questions")["status"], "ok", rep["summary"])
        n = len(oz.question_items)
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM hist_question")[0]["n"], n)
        self.assertGreaterEqual(oz.calls.count("/v1/question/list"), 2)
        runner.run("M1", "questions", opener=oz, sleep=NOSLEEP)
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM hist_question")[0]["n"], n)
        q = db.rows("SELECT * FROM hist_question WHERE question_id='q1'")[0]
        self.assertEqual((q["sku"], q["status"], q["answers_count"]), (9001, "PROCESSED", 1))
        ctx = type("C", (), {"code": "M1", "extra": {}, "settings": config.settings()})()
        self.assertIsNotNone(questions._since(ctx))
        d2 = (config.now_utc().date() - timedelta(days=4)).isoformat()
        db.upsert("snap_price", [{"shop": "M1", "slot": d + "T06:00", "date_msk": d, "product_id": 101, "sku": 9001}
                                 for d in (d2, (config.now_utc().date() - timedelta(days=3)).isoformat())])
        db.upsert("dim_sku", [{"shop": "M1", "sku": 9001, "product_id": 101}])
        mart.rebuild("M1", d2)
        r = mart_row(9001, d2)
        self.assertEqual((r["questions_total"], r["questions_new"]), (3, 2))

    def test_questions_no_access(self):
        rep = runner.run("M1", "questions", opener=MockOzon(questions=False), sleep=NOSLEEP)
        self.assertEqual(self.status(rep, "questions")["status"], "skipped", rep["summary"])
        res = probe.run(shops.get("M1"), opener=MockOzon(questions=False))
        self.assertFalse(res["caps"]["questions"])
        self.assertTrue(probe.run(shops.get("M1"), opener=MockOzon())["caps"]["questions"])
        oz = MockOzon()
        shops.set_caps("M1", {"seller": True, "questions": False})
        runner.run("M1", "questions", opener=oz, sleep=NOSLEEP)
        self.assertNotIn("/v1/question/list", oz.calls)

    def test_actions_elastic_collected(self):
        rep = runner.run("M1", "products,actions", opener=MockOzon(), sleep=NOSLEEP)
        self.assertEqual(rep["status"], "ok", rep["summary"])
        x = db.rows("SELECT * FROM snap_action_product WHERE action_id=503")[0]
        self.assertEqual((x["sku"], x["current_boost"], x["max_boost"], x["price_min_elastic"]), (9003, 12, 15, 700))
        self.assertEqual(actions._price(150), 150)

    def test_parsers(self):
        rows = pricing.parse("M1", "2026-12-01", {"id": "s", "name": "N", "type": "COMP_PRICE", "enabled": False},
                             ["5", "bad"], {5: 55})
        self.assertEqual([(r["product_id"], r["sku"], r["enabled"]) for r in rows], [(5, 55, 0)])
        q = questions.parse("M1", [{"id": "1", "sku": "9", "published_at": "2026-12-01T21:30:00Z"}, {"sku": 1}])
        self.assertEqual([(r["question_id"], r["sku"], r["date_msk"]) for r in q], [("1", 9, "2026-12-02")])


class MoscowDayTest(DataTest):
    """date_msk заказа — по Москве от времени создания: 23:30 МСК — тот же день, 00:30 МСК — следующий."""

    def test_orders_and_report(self):
        def posting(pn, created):
            return {"posting_number": pn, "order_number": pn, "created_at": created, "in_process_at": created,
                    "status": "delivered", "products": [{"sku": 1, "quantity": 1, "price": "100"}],
                    "financial_data": {"products": [{"product_id": 1, "price": 100}]}}
        heads, items = orders.parse("M1", [posting("A", "2026-12-01T20:30:00Z"),       # 23:30 МСК
                                           posting("B", "2026-12-01T21:30:00Z"),       # 00:30 МСК 2 декабря
                                           posting("C", "2026-12-01T21:30:00")], lambda p: "FBO")
        self.assertEqual([r["date_msk"] for r in items], ["2026-12-01", "2026-12-02", "2026-12-02"])
        self.assertEqual([r["date_msk"] for r in heads], ["2026-12-01", "2026-12-02", "2026-12-02"])
        db.upsert("hist_posting", heads)
        db.upsert("hist_posting_item", items)
        mart.rebuild("M1", "2026-12-01", "2026-12-02")
        self.assertEqual(mart_row(1, "2026-12-01")["orders_qty"], 1)
        self.assertEqual(mart_row(1, "2026-12-02")["orders_qty"], 2)
        # отчёт ЛК: время уже московское
        csv = ('"Номер отправления";"Принят в обработку";"SKU";"Оплачено покупателем";"Количество"\n'
               '"A";"2026-12-01 23:30:00";"1";"85";"1"\n"B";"02.12.2026 00:30:00";"1";"";"1"\n')
        rows = {r["posting_number"]: r for r in fbo_report.parse_csv("M1", csv.encode(), "2026-12-02T10:00:00Z")}
        self.assertEqual((rows["A"]["date_msk"], rows["B"]["date_msk"]), ("2026-12-01", "2026-12-02"))
        self.assertEqual((rows["A"]["paid_first_seen_at"], rows["B"]["paid_first_seen_at"]), ("2026-12-02T10:00:00Z", None))


class PaycheckTest(DataTest):
    def test_first_seen_kept_and_reports(self):
        r0 = {"shop": "M1", "posting_number": "A", "sku": 1, "date_msk": "2026-12-01", "quantity": 1, "status": "Доставлен"}
        db.upsert("hist_fbo_report", [dict(r0, paid_total=None, customer_price=None, paid_first_seen_at=None,
                                           first_seen_at="2026-12-01T12:00:00Z")])
        db.upsert("hist_fbo_report", [dict(r0, paid_total=85, customer_price=85, paid_first_seen_at="2026-12-03T05:00:00Z")])
        db.upsert("hist_fbo_report", [dict(r0, paid_total=85, customer_price=85, paid_first_seen_at="2026-12-05T05:00:00Z",
                                           first_seen_at="2026-12-05T05:00:00Z")])
        x = db.rows("SELECT * FROM hist_fbo_report")[0]
        self.assertEqual((x["paid_first_seen_at"], x["first_seen_at"]), ("2026-12-03T05:00:00Z", "2026-12-01T12:00:00Z"))
        db.upsert("hist_posting_item", [{"shop": "M1", "scheme": "FBO", "posting_number": "A", "sku": 1,
                                         "date_msk": "2026-12-01", "quantity": 1, "price": 100, "customer_price": 85}])
        db.upsert("hist_posting", [{"shop": "M1", "posting_number": "A", "scheme": "FBO", "date_msk": "2026-12-01"}])
        db.upsert("hist_accrual", [
            {"shop": "M1", "date_msk": "2026-12-06", "accrual_id": 7, "unit_number": "A", "line": "p:1:sale_price",
             "kind": "sale_price", "sku": 1, "quantity": 1, "amount": 95},
            {"shop": "M1", "date_msk": "2026-12-06", "accrual_id": 7, "unit_number": "A", "line": "p:1:bonus",
             "kind": "bonus", "sku": 1, "quantity": 1, "amount": 10}])
        c = paycheck.compare("M1")
        self.assertEqual(c["report_vs_orders"], {"rows": 1, "equal": 1, "orders_empty": 0})
        self.assertEqual((c["report_vs_accruals"]["diff_median"], c["report_vs_accruals"]["diff_equals_points"]), (10, 1))
        d = paycheck.delay("M1")
        self.assertEqual((d["report"]["median"], d["accruals"]["median"]), (2, 5))
        self.assertIn("Задержка", paycheck.markdown("M1"))


class ExperimentTest(DataTest):
    def test_experiment_event(self):
        key = events.save_manual({"shop": "M1", "type": "experiment", "at_msk": "2026-12-01 10:00", "scope": "shop",
                                  "exp_change": ["ads", "price"], "exp_goal": "Проверить эластичность",
                                  "control_sku": "9002"})
        e = db.rows("SELECT * FROM events WHERE event_key=?", (key,))[0]
        self.assertEqual((e["type"], e["exp_change"], e["exp_goal"], e["control_sku"]),
                         ("experiment", "price,ads", "Проверить эластичность", 9002))
        self.assertIn("цена", e["title"])
        lst = events.listing({"shop": "M1", "types": ["experiment"]})
        self.assertEqual(len(lst["events"]), 1)
        self.assertIn("experiment", lst["manual_types"])
        with self.assertRaises(ValueError):
            events.save_manual({"shop": "M1", "type": "experiment", "at_msk": "2026-12-01 10:00", "scope": "shop"})
        with self.assertRaises(ValueError):
            events.save_manual({"shop": "M1", "type": "experiment", "at_msk": "2026-12-01 10:00", "scope": "shop",
                                "exp_change": "price", "control_sku": "abc"})
