"""Аудит 10.12.2026: каждая ошибка — сначала тест, который её воспроизводит (синтетические ответы MockOzon)."""
from tests.base import DataTest
from ozondata import db, runner
from ozondata.collectors import pricing
from ozondata.mock import MockOzon

NOSLEEP = lambda s: None  # noqa: E731


def status_of(rep, name):
    return {x["collector"]: x for x in rep["items"]}[name]


class PricingStrategyLimitTest(DataTest):
    """1. /v1/pricing-strategy/list: Озон принимает limit строго внутри (0, 50) — 50 даёт HTTP 400."""

    def test_limit_inside_range(self):
        self.assertTrue(0 < pricing.PAGE < 50, pricing.PAGE)

    def test_two_pages(self):
        self.add_shops(1)
        oz = MockOzon()
        n = pricing.PAGE + 3                          # стратегий больше страницы — нужна вторая
        oz.STRATEGIES = [{"id": "st-%d" % i, "name": "S%d" % i, "type": "COMP_PRICE", "enabled": True,
                          "updated_at": "2026-11-25T10:00:00Z"} for i in range(n)]
        oz.STRATEGY_PRODUCTS = {"st-0": ["101"], "st-%d" % (n - 1): ["103"]}   # последняя — на 2-й странице
        runner.run("M1", "products", opener=oz, sleep=NOSLEEP)
        rep = runner.run("M1", "pricing_strategy", opener=oz, sleep=NOSLEEP)
        self.assertEqual(status_of(rep, "pricing_strategy")["status"], "ok", rep["summary"])
        got = {r["sku"]: r["strategy_id"] for r in db.rows("SELECT * FROM snap_pricing_strategy")}
        self.assertEqual(got, {9001: "st-0", 9003: "st-%d" % (n - 1)})
        pages = [b["page"] for p, b in oz.bodies if p == "/v1/pricing-strategy/list"]
        self.assertEqual(pages, [1, 2])


class ObservationStatusTest(DataTest):
    """2. Ошибка источника — «нет наблюдения», успешный пустой ответ — «успешно, пусто»; повтор слота не плодит записи."""

    def run_day(self, oz, d, hour=7):
        from datetime import datetime, timezone, timedelta
        from unittest import mock
        msk = datetime.fromisoformat("%sT%02d:40:00" % (d, hour))
        utc = (msk - timedelta(hours=3)).replace(tzinfo=timezone.utc)
        with mock.patch("ozondata.config.now_msk", return_value=msk), \
                mock.patch("ozondata.config.now_utc", return_value=utc):
            return runner.run("M1", "pricing_strategy", opener=oz, sleep=NOSLEEP)

    def test_three_days(self):
        from ozondata import coverage
        self.add_shops(1)
        oz = MockOzon()
        runner.run("M1", "products", opener=oz, sleep=NOSLEEP)
        self.run_day(oz, "2026-11-18")                            # 1-й день: источник отработал, есть строки
        oz.fail["/v1/pricing-strategy/list"] = 500
        self.run_day(oz, "2026-11-19")                            # 2-й: упал
        del oz.fail["/v1/pricing-strategy/list"]
        oz.STRATEGIES = []
        self.run_day(oz, "2026-11-20")                            # 3-й: успешно, но пусто
        got = {d: s for d, s in coverage.day_status("M1", "pricing_strategy").items()}
        self.assertEqual(got, {"2026-11-18": "data", "2026-11-19": "missing", "2026-11-20": "empty"})
        self.assertEqual([coverage.LABELS[got[d]] for d in sorted(got)], ["есть", "пропуск", "успешно, пусто"])
        n = len(db.rows("SELECT 1 FROM source_observation"))
        self.run_day(oz, "2026-11-20")                            # тот же слот ещё раз — записей не больше
        oz.fail["/v1/pricing-strategy/list"] = 500
        self.run_day(oz, "2026-11-18")                            # повтор слота с ошибкой не стирает наблюдение
        self.assertEqual(len(db.rows("SELECT 1 FROM source_observation")), n)
        self.assertEqual(coverage.day_status("M1", "pricing_strategy")["2026-11-18"], "data")
        s = {x["collector"]: x for x in coverage.summary("M1", today="2026-11-20")}["pricing_strategy"]
        self.assertEqual((s["first_date"], s["days"], s["days_data"], s["days_empty"], s["days_missing"]),
                         ("2026-11-18", 3, 1, 1, 1))


class NoAccessStatusTest(DataTest):
    """3. Отзывы и вопросы без доступа — отдельный статус в журнале запуска, а не «0 строк»."""

    def test_reviews_questions_no_access(self):
        self.add_shops(1)
        oz = MockOzon(reviews=False, questions=False)
        rep = runner.run("M1", "products,reviews,questions", opener=oz, sleep=NOSLEEP)
        for name in ("reviews", "questions"):
            r = status_of(rep, name)
            self.assertEqual(r["outcome"], "no_access", r)
            self.assertIn("%s: нет доступа" % name, rep["summary"])
        m = {x["collector"]: x for x in db.rows("SELECT * FROM run_methods WHERE run_id=?", (rep["run_id"],))}
        self.assertEqual(m["reviews"]["outcome"], "no_access")
        self.assertIsNone(m["reviews"]["rows"])                  # не «0 отзывов»
        from ozondata import coverage
        self.assertEqual(set(coverage.day_status("M1", "reviews").values()), {"no_access"})


class DiscountMethodTest(DataTest):
    """4. Скидка Озона: метод подписан, ноль и неизвестная оплата — отдельно, дата по Москве, 2 шт в отправлении."""

    def test_unit_vs_sum_mean(self):
        from ozondata import discount
        a = discount._agg([(1, 100, 50), (2, 200, 150)])
        self.assertEqual(a["ozon_disc_mean"], 30.0)               # по суммам в рублях: 1 − 350/500
        self.assertEqual(a["ozon_disc_unit_mean"], 33.33)         # по штукам: (50 + 25 × 2) / 3
        self.assertEqual(a["method"], discount.METHOD)
        self.assertEqual(a["units"], 3)

    def test_zero_and_unknown_paid_apart(self):
        from ozondata import discount
        a = discount._agg([(1, 100, 50), (2, 200, None), (1, 300, 0)])
        self.assertEqual((a["units"], a["units_paid_unknown"], a["units_paid_zero"]), (1, 2, 1))
        self.assertEqual(a["ozon_disc_mean"], 50.0)               # ноль и неизвестное в среднее не попали
        self.assertIsNone(discount._agg([(1, 100, None)])["ozon_disc_mean"])   # только неизвестные — не 0 и не 100 %
        self.assertEqual(discount._agg([(1, 100, None)])["units_paid_unknown"], 1)

    def test_moscow_date(self):
        from ozondata.collectors.orders import order_day
        self.assertEqual(order_day("2026-11-18T21:30:00Z"), "2026-11-19")
        self.assertEqual(order_day("2026-11-18T20:59:59Z"), "2026-11-18")

    def test_two_units_in_one_posting(self):
        from ozondata import discount
        from ozondata.collectors import fbo_report
        csv = ('"Номер заказа";"Номер отправления";"Принят в обработку";"SKU";"Артикул";"Оплачено покупателем";'
               '"Количество"\n"1";"1-1";"2026-11-19 00:30:00";"9001";"A";"300,00";"2"\n'
               '"2";"2-1";"2026-11-19 01:30:00";"9001";"A";"0";"1"\n')
        rows = {r["posting_number"]: r for r in fbo_report.parse_csv("M1", csv)}
        self.assertEqual((rows["1-1"]["customer_price"], rows["1-1"]["quantity"]), (150.0, 2))   # за 1 шт
        self.assertEqual(rows["2-1"]["paid_total"], 0)            # явный ноль, а не «неизвестно»
        db.upsert("sku_groups", [{"shop": "M1", "sku": 9001, "group_key": "G", "source": "auto"}])
        db.upsert("hist_fbo_report", list(rows.values()))
        db.upsert("hist_posting_item", [
            {"shop": "M1", "scheme": "FBO", "posting_number": "1-1", "order_number": "1", "sku": 9001,
             "created_at": "2026-11-18T21:30:00Z", "date_msk": "2026-11-19", "status": "delivered", "quantity": 2,
             "price": 200, "customer_price": None},
            {"shop": "M1", "scheme": "FBO", "posting_number": "2-1", "order_number": "2", "sku": 9001,
             "created_at": "2026-11-18T22:30:00Z", "date_msk": "2026-11-19", "status": "delivered", "quantity": 1,
             "price": 200, "customer_price": None}])
        fbo_report.apply_to_orders("M1")
        discount.rebuild("M1")
        c = db.rows("SELECT * FROM discount_curve WHERE level='group' AND item='G'")[0]
        self.assertEqual(c["date_msk"], "2026-11-19")
        self.assertEqual((c["units"], c["units_paid_zero"], c["units_paid_unknown"]), (2, 1, 0))
        self.assertEqual((c["ozon_disc_median"], c["ozon_disc_mean"], c["ozon_disc_unit_mean"]), (25.0, 25.0, 25.0))
        self.assertEqual(c["method"], discount.METHOD)


class BatchStartTest(DataTest):
    """5. Старт партии: «Округление» — не акция; общий источник старта batch_start для всех потребителей."""

    def item(self, d, pn, price, acts, sku=1, q=1):
        return {"shop": "M1", "scheme": "FBO", "posting_number": pn, "order_number": pn, "sku": sku,
                "created_at": "%sT07:00:00Z" % d, "date_msk": d, "status": "delivered", "quantity": q,
                "price": price, "customer_price": price * .8, "actions": acts}

    def test_rounding_is_not_action(self):
        from ozondata import discount
        db.upsert("sku_groups", [{"shop": "M1", "sku": 1, "group_key": "G", "source": "auto"}])
        rows = [self.item("2026-11-19", "A1", 8500, '["Округление"]'),
                self.item("2026-11-20", "A2", 8500, '["Округление"]'),
                self.item("2026-11-22", "A3", 3500, '["Скидка Ozon", "Округление"]'),
                self.item("2026-11-23", "A4", 3500, '["Скидка Ozon"]')]
        db.upsert("hist_posting_item", rows)
        discount.rebuild("M1")
        b = db.rows("SELECT * FROM discount_batch WHERE group_key='G'")[0]
        s = db.rows("SELECT * FROM batch_start WHERE shop='M1' AND group_key='G'")[0]
        self.assertEqual((b["start_date"], b["action_start_date"]), ("2026-11-22", "2026-11-22"))
        self.assertEqual((s["start_date"], s["start_price"], s["start_rule"]), ("2026-11-22", 3500, "action"))
        self.assertEqual((s["action_confirmed"], s["confirm_source"]), (1, "orders"))
        self.assertEqual(s["fact_at"], "2026-11-22T07:00:00Z")    # первый заказ, подтвердивший старт
        self.assertTrue(s["known_at"])                             # когда программа это установила
        self.assertIn("Скидка Ozon", s["start_actions"])
        self.assertNotIn("Округление", s["start_actions"])
        known = s["known_at"]
        discount.rebuild("M1")                                     # старт не поменялся — момент знания тот же
        self.assertEqual(db.rows("SELECT known_at FROM batch_start WHERE group_key='G'")[0]["known_at"], known)

    def test_mart_action_share_ignores_rounding(self):
        from ozondata import mart
        db.upsert("hist_posting_item", [self.item("2026-11-19", "B1", 8500, '["Округление"]'),
                                        self.item("2026-11-19", "B2", 8500, '["Скидка Ozon"]')])
        mart.rebuild("M1", "2026-11-19", "2026-11-19")
        r = db.rows("SELECT action_units_share FROM mart_daily_sku WHERE sku=1 AND date_msk='2026-11-19'")[0]
        self.assertEqual(r["action_units_share"], 50.0)


class GroupsTest(DataTest):
    """6. Группы-даты получают понятное имя (ключ не меняется); у проданных карточек всегда есть группа."""

    def test_date_key_display_name(self):
        from ozondata import groups
        self.add_shops(1)
        runner.run("M1", "products", opener=MockOzon(), sleep=NOSLEEP)
        # старая установка: ключ группы — голая дата (так группы назывались раньше)
        db.upsert("sku_groups", [{"shop": "M1", "sku": 9001, "group_key": "2026-10-26", "source": "auto"},
                                 {"shop": "M1", "sku": 9003, "group_key": "2026-10-21", "source": "manual"}])
        groups.refresh_auto("M1")
        g = {r["sku"]: r for r in db.rows("SELECT * FROM sku_groups WHERE shop='M1'")}
        self.assertEqual(g[9001]["group_key"], "2026-10-26")      # история ключа не теряется
        self.assertEqual(g[9001]["group_name"], "Карта памяти 26.10.2026")
        self.assertEqual(g[9003]["group_name"], "Флеш-накопитель 21.10.2026")
        self.assertEqual(groups.display_name("M1", "Карта памяти 20.11.2026"), "Карта памяти 20.11.2026")
        lst = {r["sku"]: r for r in groups.listing("M1")}
        self.assertEqual(lst[9001]["group_name"], "Карта памяти 26.10.2026")

    def test_archived_and_order_only_cards_get_group(self):
        from ozondata import groups
        self.add_shops(1)
        oz = MockOzon()
        # старые партии: в архиве (в /v3/product/list с visibility ALL их нет) и совсем без карточки
        oz.archived = {9101: (201, "1микро128", "Карта памяти microSD 128 ГБ", "2026-08-01T10:00:00Z", 91565),
                       9102: (202, "5 юсб 256", "Флешка USB 256 ГБ", "2026-08-03T10:00:00Z", 970000002)}
        db.upsert("hist_posting_item", [
            {"shop": "M1", "scheme": "FBO", "posting_number": "P%d" % i, "order_number": "P%d" % i, "sku": sku,
             "offer_id": off, "name": name, "created_at": "2026-09-01T07:00:00Z", "date_msk": "2026-09-01",
             "status": "delivered", "quantity": 1, "price": 1000}
            for i, (sku, off, name) in enumerate([(9101, "1микро128", "Карта памяти microSD 128 ГБ"),
                                                  (9102, "5 юсб 256", "Флешка USB 256 ГБ"),
                                                  (9103, "8юсб32", "Флешка USB 32 ГБ")])])
        runner.run("M1", "products", opener=oz, sleep=NOSLEEP)
        p = {r["sku"]: r for r in db.rows("SELECT * FROM dim_product WHERE shop='M1'")}
        self.assertEqual((p[9101]["offer_id"], p[9101]["is_archived"]), ("1микро128", 1))
        g = {r["sku"]: r for r in db.rows("SELECT * FROM sku_groups WHERE shop='M1'")}
        self.assertEqual(g[9101]["group_key"], "Карта памяти 01.08.2026")
        self.assertEqual(g[9102]["group_key"], "Флеш-накопитель 03.08.2026")
        self.assertIn(9103, g)                                    # карточки нет вовсе — группа по заказам
        self.assertEqual(g[9103]["offer_id"], "8юсб32")
        self.assertEqual(groups.unlinked("M1"), [])               # проданных товаров без группы нет


class PriceSourceTest(DataTest):
    """7. Цена продавца: настройка в кабинете (снимки цен) и фактическая цена позиции заказа — разные величины,
    у дат изменений и полей заказов указан источник."""

    def snap(self, slot, price, mkt):
        return {"shop": "M1", "slot": slot, "snapshot_at": slot + ":00Z", "date_msk": slot[:10], "product_id": 101,
                "sku": 9001, "price": price, "marketing_seller_price": mkt}

    def test_event_value_source(self):
        from ozondata import events
        db.upsert("hist_posting_item", [
            {"shop": "M1", "scheme": "FBO", "posting_number": "O%d" % d, "order_number": "O%d" % d, "sku": 9001,
             "created_at": "2026-11-%02dT07:00:00Z" % d, "date_msk": "2026-11-%02d" % d, "status": "delivered",
             "quantity": 1, "price": 1000 if d < 4 else 700} for d in range(1, 7)])
        db.upsert("snap_price", [self.snap("2026-11-10T06:00", 1500, 900), self.snap("2026-11-11T06:00", 1500, 900),
                                 self.snap("2026-11-12T06:00", 1500, 600), self.snap("2026-11-13T06:00", 1500, 600)])
        events.rebuild("M1")
        ev = db.rows("SELECT * FROM events WHERE type='seller_price' ORDER BY at")
        self.assertEqual([(e["value_source"], e["old_value"], e["new_value"]) for e in ev],
                         [("order_item_price", "1000", "700"), ("cabinet_marketing_seller_price", "900", "600")])

    def test_no_fake_change_when_field_missing(self):
        """Снимок без marketing_seller_price не сравнивается с ценой без акций (было ложное 900 → 1500)."""
        from ozondata import events
        db.upsert("snap_price", [self.snap("2026-11-10T06:00", 1500, 900), self.snap("2026-11-10T09:00", 1500, None),
                                 self.snap("2026-11-10T12:00", 1500, 900), self.snap("2026-11-10T15:00", 1500, 900)])
        events.rebuild("M1")
        self.assertEqual(db.rows("SELECT * FROM events WHERE type='seller_price'"), [])

    def test_order_fields_source(self):
        from ozondata.collectors import fbo_report, orders
        posting = {"posting_number": "1-1", "order_number": "1", "created_at": "2026-11-18T21:30:00Z",
                   "status": "delivered",
                   "products": [{"sku": 9001, "offer_id": "A", "quantity": 1, "price": "1000.00"},
                                {"sku": 9002, "offer_id": "B", "quantity": 1}],
                   "financial_data": {"products": [{"product_id": 9001, "customer_price": 0},
                                                   {"product_id": 9002, "price": 900, "customer_price": 0}]}}
        _, items = orders.parse("M1", [posting], lambda p: "FBO")
        it = {r["sku"]: r for r in items}
        self.assertEqual((it[9001]["price_source"], it[9002]["price_source"]),
                         ("posting_product_price", "financial_data_price"))
        self.assertIsNone(it[9001]["customer_price_source"])        # API не отдал — источника нет
        db.upsert("hist_posting_item", items)
        db.upsert("hist_fbo_report", [{"shop": "M1", "posting_number": "1-1", "sku": 9001, "paid_total": 800,
                                       "quantity": 1, "customer_price": 800}])
        fbo_report.apply_to_orders("M1")
        r = db.rows("SELECT customer_price, customer_price_source FROM hist_posting_item WHERE sku=9001")[0]
        self.assertEqual((r["customer_price"], r["customer_price_source"]), (800, "fbo_report"))
