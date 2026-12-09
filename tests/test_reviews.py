"""Отзывы на свои товары: сбор /v2/review/list, пропуск без подписки, накопительный расчёт в витрине."""
from datetime import timedelta

from tests.base import DataTest
from ozondata import config, db, mart, probe, runner, shops
from ozondata.collectors import reviews
from ozondata.mock import MockOzon, review

NOSLEEP = lambda s: None  # noqa: E731


def day(n):
    """Дата n дней назад (по UTC — у теста время публикации задано в UTC)."""
    return (config.now_utc().date() - timedelta(days=n)).isoformat()


class ReviewsTest(DataTest):
    def setUp(self):
        super().setUp()
        self.add_shops(1)

    def status(self, rep):
        return {x["collector"]: x for x in rep["items"]}["reviews"]

    def test_collect_twice_no_duplicates(self):
        oz = MockOzon(reviews=True)
        oz.review_items += [review("x%d" % i, 9002, 4, "%sT08:%02d:00Z" % (day(1), i)) for i in range(150)]
        r1 = runner.run("M1", "reviews", opener=oz, sleep=NOSLEEP)
        self.assertEqual(self.status(r1)["status"], "ok", r1["summary"])
        n = len(oz.review_items)
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM hist_review")[0]["n"], n)
        self.assertGreaterEqual(oz.calls.count("/v2/review/list"), 2)     # больше одной страницы
        r2 = runner.run("M1", "reviews", opener=oz, sleep=NOSLEEP)
        self.assertEqual(self.status(r2)["status"], "ok")
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM hist_review")[0]["n"], n, "повтор не должен плодить дубли")
        x = db.rows("SELECT * FROM hist_review WHERE review_id='r5'")[0]
        self.assertEqual((x["sku"], x["rating"], x["status"], x["is_rating_participant"]), (9001, 1, "NEW", 0))
        self.assertEqual(x["date_msk"], day(3))
        # статус отзыва поменялся у Озона — повторный сбор обновляет строку
        oz.review_items[5]["status"] = "PROCESSED"
        runner.run("M1", "reviews", opener=oz, sleep=NOSLEEP)
        self.assertEqual(db.rows("SELECT status FROM hist_review WHERE review_id='r6'")[0]["status"], "PROCESSED")

    def test_repeat_asks_only_recent(self):
        oz = MockOzon(reviews=True)
        runner.run("M1", "reviews", opener=oz, sleep=NOSLEEP)
        ctx = type("C", (), {"code": "M1", "extra": {}, "settings": config.settings()})()
        since = reviews._since(ctx)
        self.assertIsNotNone(since)          # после первого сбора — не всё, а последние 30 дней
        self.assertLessEqual((config.now_utc() - since).days, 31)

    def test_skipped_without_subscription(self):
        # проверки доступа не было — Озон отвечает 403, это «пропущено», а не ошибка
        rep = runner.run("M1", "reviews", opener=MockOzon(reviews=False), sleep=NOSLEEP)
        self.assertEqual(self.status(rep)["status"], "skipped", rep["summary"])
        self.assertEqual(rep["status"], "ok")
        # проверка доступа показала, что отзывов нет, — метод даже не вызывается
        oz = MockOzon(reviews=False)
        res = probe.run(shops.get("M1"), opener=oz)
        self.assertFalse(res["caps"]["reviews"])
        oz.calls.clear()
        rep = runner.run("M1", "reviews", opener=oz, sleep=NOSLEEP)
        self.assertEqual(self.status(rep)["status"], "skipped")
        self.assertNotIn("/v2/review/list", oz.calls)
        self.assertEqual(db.rows("SELECT COUNT(*) n FROM hist_review")[0]["n"], 0)
        # без отзывов колонки витрины пустые, а не нули
        db.upsert("hist_analytics_sku_day", [{"shop": "M1", "date_msk": day(0), "sku": 9001, "ordered_units": 1}])
        mart.rebuild("M1", day(0))
        m = db.rows("SELECT product_reviews, product_rating FROM mart_daily_sku WHERE sku=9001")[0]
        self.assertEqual((m["product_reviews"], m["product_rating"]), (None, None))

    def test_probe_finds_reviews(self):
        res = probe.run(shops.get("M1"), opener=MockOzon(reviews=True))
        self.assertTrue(res["caps"]["reviews"])
        st = {r["method"]: r["status"] for r in res["results"]}
        self.assertEqual(st["/v2/review/list"], "ok")

    def test_mart_cumulative_without_future(self):
        oz = MockOzon(reviews=True)
        oz.review_items = [
            review("a", 9001, 5, day(3) + "T10:00:00Z"),
            review("b", 9001, 3, day(2) + "T22:30:00Z"),     # по Москве — уже следующий день
            review("c", 9001, 4, day(1) + "T09:00:00Z"),
            review("d", 9001, 1, day(0) + "T00:30:00Z", participant=False),   # в среднюю не входит
            review("e", 9001, 2, day(0) + "T05:00:00Z"),
        ]
        runner.run("M1", "reviews", opener=oz, sleep=NOSLEEP)
        days = [day(i) for i in range(3, -1, -1)]
        db.upsert("hist_analytics_sku_day", [{"shop": "M1", "date_msk": d, "sku": s, "ordered_units": 1}
                                             for d in days for s in (9001, 9002)])
        mart.rebuild("M1", days[0], days[-1])
        m = {(r["sku"], r["date_msk"]): r for r in db.rows("SELECT * FROM mart_daily_sku")}

        def got(sku, d):
            r = m[(sku, d)]
            return r["product_reviews"], r["product_reviews_new"], r["product_rating"]
        self.assertEqual(got(9001, day(3)), (1, 1, 5.0))
        self.assertEqual(got(9001, day(2)), (1, 0, 5.0))      # отзыв «b» — уже 1-й день по Москве
        self.assertEqual(got(9001, day(1)), (3, 2, 4.0))      # (5 + 3 + 4) / 3; отзывы сегодняшнего дня не видны
        self.assertEqual(got(9001, day(0)), (5, 2, 3.5))      # (5 + 3 + 4 + 2) / 4
        self.assertEqual(got(9002, day(1)), (0, 0, None))     # отзывы собираются, но у товара их нет
        # показатели доступны «Аналитике»
        s = mart.series("M1", "product_reviews_new", days[0], days[-1], skus=[9001])
        self.assertEqual(s["summary"]["total"], 5)

    def test_parse(self):
        rows = reviews.parse("M1", [{"id": "z", "sku": "9001", "rating": 7, "published_at": "2026-12-01T21:10:00Z"},
                                    {"sku": 1}])
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["sku"], rows[0]["rating"], rows[0]["date_msk"]), (9001, None, "2026-12-02"))
