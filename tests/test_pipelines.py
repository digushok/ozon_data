"""Проверки сборов на границах страниц, пачек и периодов. Сеть заменена тестовыми ответами."""
import json
import sqlite3
import threading
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.base import DataTest
from ozondata import competitors, db, http, mart, perfreport, raw, runner, stockflow
from ozondata.collectors import ads, finance, util
from ozondata.mock import MockOzon


class PipelineTest(DataTest):
    def test_ordered_pages(self):
        ctx = SimpleNamespace(io=nullcontext)
        barrier = threading.Barrier(3, timeout=5)

        def source(i):
            if i < 3:
                barrier.wait()
            yield from [(i, j) for j in range(i % 4)]

        tasks = [lambda i=i: source(i) for i in range(11)]
        self.assertEqual(list(util.ahead(ctx, tasks, width=3, ordered=True)),
                         [(i, j) for i in range(11) for j in range(i % 4)])

    def test_ordered_stop_and_failure(self):
        ctx = SimpleNamespace(io=nullcontext)
        for error in (http.Stopped(), ValueError("отказ")):
            def bad():
                raise error

            def many():
                yield from range(1000)

            before = set(threading.enumerate())
            with self.assertRaises(type(error)):
                list(util.ahead(ctx, [many, bad, many, many], width=3, ordered=True))
            self.assertFalse(set(threading.enumerate()) - before)

    def test_finance_cursor_failure_keeps_previous_day(self):
        code = self.add_shops(1)[0]
        days = ["2026-12-%02d" % n for n in range(9, 0, -1)]
        ctx = SimpleNamespace(code=code, seller=Mock(), settings={}, extra={}, io=nullcontext)
        db.upsert("hist_accrual", [dict(shop=code, date_msk=days[1], accrual_id=999, line="total", amount=7)])

        def reply(path, body):
            if path.endswith("/types"):
                return {}
            day, last = body["date"], body.get("last_id")
            if day == days[1] and last:
                raise http.ApiError(500, "ошибка второй страницы")
            i = int(day[-2:]) * 10 + int(bool(last))
            return {"accruals": [{"accrual_id": i, "total_amount": {"amount": i}}],
                    "last_id": "" if last else "next"}

        ctx.seller.post.side_effect = reply
        with patch.object(finance, "days_to_load", return_value=days):
            self.assertEqual(finance.run(ctx), 16)
        self.assertEqual([d for d, in db.tuples("SELECT date_msk FROM fin_days ORDER BY rowid")],
                         [d for d in days if d != days[1]])
        for day in days:
            values = list(db.tuples("SELECT amount FROM hist_accrual WHERE date_msk=? ORDER BY amount", (day,)))
            start = 10 * int(day[-2:])
            self.assertEqual(values, [(7,)] if day == days[1] else [(start,), (start + 1,)])

    def test_batch_variable_limit_and_rollback(self):
        c = db.connect()
        c.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 64)
        rows = [dict(shop="M1", sku=i, cost=i) for i in range(135)]
        self.assertEqual(db.upsert("dim_cost", rows + [dict(rows[2], cost=12)]), 136)
        self.assertEqual(c.execute("SELECT cost FROM dim_cost WHERE sku=2").fetchone()[0], 12)
        with self.assertRaises(sqlite3.ProgrammingError):
            db.upsert("dim_cost", rows + [dict(rows[0], cost=object())])
        self.assertEqual(c.execute("SELECT cost FROM dim_cost WHERE sku=2").fetchone()[0], 12)

    def test_raw_success_and_non_json(self):
        for response, content in [({"товар": ["Карта", None]}, None), ([1, 2], None),
                                  ({"_text": "сбой"}, b"<error>")]:
            body = content or json.dumps(response, ensure_ascii=False).encode()
            file = raw.save("M1", "seller", "/test", {"a": "я"}, response, 200, json_bytes=body)
            saved = raw.load(file)
            self.assertEqual(saved["request"], {"a": "я"})
            self.assertEqual(saved["response"], response)

    def test_shared_cards_for_one_run_only(self):
        for shop in self.add_shops(2):
            for group in ("a", "b"):
                competitors.save(shop, group, "5555555", marketplace="ozon")
                competitors.save(shop, group, "100001", marketplace="wb")
        for _ in range(2):
            m = MockOzon()
            r = runner.run("all", "competitors", opener=m, sleep=lambda _: None)
            self.assertEqual(r["status"], "ok", r["summary"])
            self.assertEqual(m.calls.count("/product/5555555/"), 1)
            self.assertEqual(sum(path.startswith("/cards/") for path in m.calls), 1)
            self.assertEqual(db.counts()["snap_competitor_price"], 8)

    def test_cpc_uses_past_campaign_type_once(self):
        db.upsert("ad_campaigns", [dict(shop="M1", campaign_id="1", date_msk=d, adv_object_type=t)
                  for d, t in [("2026-01-01", "SKU"), ("2026-01-02", "SKU"), ("2026-01-03", "BANNER")]])
        db.upsert("hist_ad_campaign_day", [dict(shop="M1", campaign_id="1", date_msk="2026-01-03", views=5)])
        self.assertEqual(ads._cpc_campaign_ids(SimpleNamespace(code="M1"), "2026-01-03"), ["1"])

    def test_csv_more_than_preview(self):
        data = "Название\nSKU;Цена;Дата\n" + "9001;44;01.12.2026\n" * 25 + "Всего;1100;\n"
        rows = list(perfreport.iter_report(data.encode()))
        self.assertEqual(len(rows), 25)
        self.assertEqual(rows[-1][1]["Цена"], "44")

    def test_stock_boundaries(self):
        rows = [(s, i) for i, s in enumerate("aabbcc")]
        self.assertEqual(stockflow._between(rows, "a", "b"), rows[2:4])
        self.assertEqual(stockflow._between(rows, "b", "b"), [])

    def test_mixed_order_and_carried_rating(self):
        shop = self.add_shops(1)[0]
        first, last = "2026-11-30", "2026-12-01"
        db.upsert("hist_posting_item", [dict(shop=shop, posting_number=d, order_number="order", sku=1,
                                              date_msk=d, scheme="FBO", quantity=1) for d in (first, last)])
        db.upsert("hist_seller_rating", [dict(shop=shop, date_msk=first, rating="localization_index", value=77)])
        mart.rebuild(shop, last, last)
        self.assertEqual(list(db.tuples("SELECT multi_item_share, shop_localization FROM mart_daily_sku")),
                         [(100, 77)])
