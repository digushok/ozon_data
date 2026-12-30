"""Сравнение всех сборщиков на демо-магазине. Запуск из корня проекта: python -m tests.benchmark_collectors."""
import argparse
import hashlib
import json
import statistics
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from tests.base import DataTest
from ozondata import collectors, competitors, config, db, runner, shops
from ozondata.mock import MockOzon, supply_order


def measure_supply(case):
    """Повтор после загрузки составов. Стартуем с пустой очередью отметок о запросах актов."""
    result = {}
    for shop, mixed in zip(case.add_shops(2), (True, False)):
        oz = MockOzon()
        oz.supply_orders, oz.supply_bundles, oz.supply_acts = {}, {}, {}
        updated = config.iso(config.now_utc() - timedelta(days=4))
        heads, items = [], []
        for i in range(1, 1001 if mixed else 601):
            state = "REPORTS_CONFIRMATION_AWAITING"
            if mixed:
                state = "CANCELLED" if i <= 800 else "COMPLETED" if i <= 900 else "IN_TRANSIT"
            oz.supply_orders[i] = supply_order(i, state, updated, 154, 501, "Склад")
            bundle = f"b-{i}-0"
            oz.supply_bundles[bundle] = [{"sku": 9001, "quantity": i}]
            heads.append(dict(shop=shop, order_id=i, supply_id=i * 10, state=state, supply_state=state,
                              state_updated_at=updated, items_count=1, qty_declared=i, bundle_id=bundle,
                              is_closed=int(state == "CANCELLED")))
            items.append(dict(shop=shop, order_id=i, supply_id=i * 10, sku=9001, qty_declared=i))
        db.upsert("hist_supply_order", heads)
        db.upsert("hist_supply_order_item", items)
        db.upsert("dim_cluster", [dict(macrolocal_cluster_id=154, cluster_name="Москва")])
        db.upsert("run_methods", [dict(run_id=0, shop=shop, collector="supply_orders", status="ok")])
        counts = []
        for _ in range(5 if mixed else 2):
            oz.calls.clear()
            report = runner.run(shop, "supply_orders", opener=oz, schedule="refresh", sleep=lambda _: None)
            if report["status"] != "ok":
                raise RuntimeError(report["summary"])
            counts.append(len(oz.calls))
            saved = dict(db.tuples("SELECT order_id, qty_declared FROM hist_supply_order_item WHERE shop=?", (shop,)))
            if saved != {i: i for i in oz.supply_orders}:
                raise AssertionError("Изменился состав поставок")
        result["mixed_1000" if mixed else "awaiting_600"] = counts
    return result


def snapshot():
    """Отпечатки результатов без журналов запуска, имён сырых файлов и их порядковых номеров."""
    result = {}
    for t in db.TABLES:
        name = t["name"]
        if name in ("raw_responses", "runs", "run_methods", "source_observation"):
            continue
        cols = [n for n, _, _ in t["columns"] if n not in ("raw_id", "act_checked_at")]
        sql = "SELECT %s FROM %s" % (", ".join(cols), name)
        rows = sorted(repr(row) for row in db.tuples(sql))
        result[name] = [len(rows), hashlib.sha256("\n".join(rows).encode()).hexdigest()]
    return result


def measure(case, delay, repeats):
    shop = case.add_shops(1, perf=True)[0]
    shops.set_caps(shop, dict(seller=True, premium_pro=True, ads=True, ads_cpc=True, ads_cpo=True,
                              reviews=True, questions=True))
    competitors.save(shop, "test", "100001", marketplace="wb")
    competitors.save(shop, "test", "5555555", marketplace="ozon")

    def run(schedule=None, wait=0, slot=None):
        mock = MockOzon(reviews=True)

        def opener(req, timeout=None):
            if wait:
                time.sleep(wait)
            return mock(req, timeout)
        start = time.perf_counter()
        rep = runner.run(shop, "all", schedule=schedule, opener=opener, sleep=lambda _: None, slot=slot)
        elapsed = time.perf_counter() - start
        if rep["status"] != "ok" or any(x["status"] != "ok" for x in rep["items"]):
            raise RuntimeError(rep["summary"])
        return elapsed, sum(x["requests"] for x in rep["items"])

    def repeat(fn):
        samples = [fn(i) for i in range(repeats)]
        return {"seconds": round(statistics.median(t for t, _ in samples), 4),
                "requests": [n for _, n in samples]}

    first = run()
    result = {"initial_no_delay": first, "refresh": repeat(lambda _: run("refresh", delay)),
              "tables": snapshot(), "blocks": {}}
    for block in collectors.select():
        # Имя prices совпадает с названием группы. В тесте запускаем строго один блок.
        with patch.object(collectors, "select", return_value=[block]):
            result["blocks"][block.name] = repeat(
                lambda i: run(wait=delay, slot=config.now_msk().strftime("%Y-%m-%dT%H:") + "%02d" % (i + 1)))
    result["after_blocks"] = snapshot()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay-ms", type=int, default=20, help="Задержка каждого ответа MockOzon")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--supply", action="store_true", help="Только нагрузочные сценарии поставок")
    args = parser.parse_args()
    if args.delay_ms < 0 or not 1 <= args.repeat <= 59:
        parser.error("Задержка должна быть неотрицательной, число повторов от 1 до 59")
    case = DataTest()
    case.setUp()
    now = datetime.now(timezone.utc).replace(hour=9, minute=0, second=0, microsecond=0)
    try:
        with patch.object(config, "now_utc", lambda: now), patch.object(config, "now_msk", lambda: now.astimezone(config.MSK)):
            result = measure_supply(case) if args.supply else measure(case, args.delay_ms / 1000, args.repeat)
        print(json.dumps(result, indent=2))
    finally:
        case.tearDown()


if __name__ == "__main__":
    main()
