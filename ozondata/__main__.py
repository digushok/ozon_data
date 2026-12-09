"""Командная строка.

  python -m ozondata collect --shop all|"Название магазина" --what all|prices|products|…
  python -m ozondata backfill --from 2026-12-01 [--shop Discon] [--what orders]
  python -m ozondata export --tables snap_price,dim_product --from 2026-12-01 --to 2026-12-31 --format csv|xlsx|parquet [--shop Discon]
  python -m ozondata probe [--shop Discon]       — пробный режим: хватает ли прав у ключей
  python -m ozondata shops                        — список магазинов
  python -m ozondata shop-add --name Discon --client-id … --api-key … [--perf-id … --perf-secret …]
  python -m ozondata dictionary                   — обновить docs/03_data_dictionary.md
  python -m ozondata paycheck [--shop M1]         — состав и задержка «оплаты покупателя» (по собранному)
  python -m ozondata serve                        — веб-интерфейс и расписание

На сервере в Docker: docker exec ozon_data python -m ozondata collect --what prices
"""
import argparse
import json
import os
import sys

from . import collectors, config, db, dictionary, export, logs, probe, runner, shops


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m ozondata", description="Сборщик статистики Ozon")
    sub = p.add_subparsers(dest="cmd")

    c = sub.add_parser("collect", help="собрать данные сейчас")
    c.add_argument("--shop", default="all", help="all или название магазина (несколько — через запятую)")
    c.add_argument("--what", default="all", help="all или через запятую: " + ", ".join(collectors.groups()))

    b = sub.add_parser("backfill", help="догрузить историю с даты")
    b.add_argument("--from", dest="date_from", required=True)
    b.add_argument("--shop", default="all", help="all или название магазина (несколько — через запятую)")
    b.add_argument("--what", default="all")

    e = sub.add_parser("export", help="выгрузить таблицы")
    e.add_argument("--tables", default="all")
    e.add_argument("--from", dest="date_from")
    e.add_argument("--to", dest="date_to")
    e.add_argument("--format", default="csv", choices=export.FORMATS)
    e.add_argument("--shop", default="all", help="all или название магазина (несколько — через запятую)")
    e.add_argument("--decimal", default=",", choices=[",", "."], help="десятичный разделитель в CSV")
    e.add_argument("--out")

    pr = sub.add_parser("probe", help="пробный режим")
    pr.add_argument("--shop", default="all", help="all или название магазина (несколько — через запятую)")

    sub.add_parser("shops", help="список магазинов")
    sa = sub.add_parser("shop-add", help="добавить магазин или изменить магазин с этим названием")
    sa.add_argument("--code", help=argparse.SUPPRESS)      # внутренний ключ, назначается сам
    sa.add_argument("--name", required=True)
    sa.add_argument("--client-id")
    sa.add_argument("--api-key")
    sa.add_argument("--perf-id")
    sa.add_argument("--perf-secret")
    sub.add_parser("dictionary", help="обновить словарь данных")
    pc = sub.add_parser("paycheck", help="состав и задержка оплаты покупателя по собранному")
    pc.add_argument("--shop", default="all")
    sub.add_parser("serve", help="веб-интерфейс и расписание")

    a = p.parse_args(argv)
    logs.setup()
    config.ensure_dirs()
    db.connect()

    if a.cmd == "collect":
        res = runner.run(a.shop, a.what, trigger="manual")
        print(res["summary"])
        return 0 if res["status"] != "error" else 1
    if a.cmd == "backfill":
        hist = [x for x in collectors.select(a.what) if x.kind == "history"]
        if not hist:
            print("Сборщиков истории пока нет — они появятся в следующих блоках (заказы, финансы, аналитика, реклама).")
            return 0
        res = runner.run(a.shop, ",".join(x.name for x in hist), trigger="backfill",
                         extra={"date_from": a.date_from})
        print(res["summary"])
        return 0
    if a.cmd == "export":
        tables = [t.strip() for t in a.tables.split(",") if t.strip()]
        sh = None if a.shop == "all" else [s["code"] for s in shops.resolve(a.shop)]
        res = export.export(tables, a.format, a.date_from, a.date_to, sh, a.decimal, a.out)
        for f in res["files"]:
            print("%-28s %8d строк  %s" % (f["table"], f["rows"], os.path.join(res["folder"], f["file"])))
        print("Архив:", res["zip"])
        return 0
    if a.cmd == "probe":
        for s in shops.resolve(a.shop):
            r = probe.run(s)
            print("\n== %s" % (s.get("name") or s["code"]))
            for x in r["results"]:
                print("  %-12s %-14s %-48s %s %s" % (x["block"], x["status"], x["method"], x["http_status"] or "",
                                                     x["message"][:80]))
            print("  Возможности:", ", ".join(k for k, v in r["caps"].items() if v is True) or "нет")
        return 0
    if a.cmd == "shops":
        for s in shops.all_shops():
            print(json.dumps({k: v for k, v in shops.public(s).items() if k != "code"}, ensure_ascii=False))
        return 0
    if a.cmd == "shop-add":
        cur = shops.by_name(a.name)
        s = shops.save({"code": a.code or (cur or {}).get("code"), "name": a.name, "client_id": a.client_id, "api_key": a.api_key,
                        "perf_client_id": a.perf_id, "perf_client_secret": a.perf_secret})
        print("Сохранён магазин", s["name"])
        return 0
    if a.cmd == "dictionary":
        path = os.path.join(config.ROOT, "docs", "03_data_dictionary.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(dictionary.markdown())
        print("Записан", path)
        return 0
    if a.cmd == "paycheck":
        from . import paycheck
        for s in shops.resolve(a.shop):
            print(paycheck.markdown(s["code"]))
        return 0
    if a.cmd == "serve" or a.cmd is None:
        from . import server
        server.main()
        return 0
    p.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
