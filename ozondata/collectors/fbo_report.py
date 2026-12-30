"""Отчёт «Заказы со склада Ozon» (FBO) — /v1/report/postings/create, как CSV из ЛК
(«Аналитика → Отчёты → Заказы → Заказы со склада Ozon»).

Зачем: API заказов (/v3/posting/fbo/list) не отдаёт, сколько заплатил покупатель (customer_price пустой),
а в отчёте есть «Оплачено покупателем». Отсюда же — фактические даты передачи в доставку и доставки.
После загрузки «Оплачено покупателем» переносится в hist_posting_item.customer_price, и считаются скидка Озона
(цена продавца → цена покупателя) и вся скидка (зачёркнутая → цена покупателя) по товару и по отправлению.

Отчёт асинхронный: создать → ждать готовности (/v1/report/info) → скачать CSV по ссылке.
Первый сбор — за год кусками по 30 дней (если Озон не примет период — кусками короче), дальше — 30 дней.
"""
import csv
import io
import logging
from datetime import timedelta

from .. import config, db
from ..http import ApiError
from . import register
from .util import dirty, intv, mart_from, step

log = logging.getLogger("ozondata.fbo_report")

FIRST_DAYS = 364
REFETCH_DAYS = 30
WINDOW = 30
WAIT_TIMEOUT = 1800
EXPORT_TIMEOUT = 600       # перед выгрузкой (freshen.py) — человек ждёт файл
FRESH_TIMEOUT = 240        # короткий отчёт для вкладки «Цены»: дольше не ждём

# колонка CSV → поле; заголовки — как в отчёте ЛК
COLS = {
    "Номер заказа": "order_number", "Номер отправления": "posting_number", "Принят в обработку": "processed_at",
    "Дата отгрузки": "shipment_date", "Статус": "status", "Дата доставки": "delivery_date",
    "Фактическая дата передачи в доставку": "handed_to_delivery_at", "Сумма для расчета тарифа": "tariff_base",
    "Название товара": "name", "SKU": "sku", "Артикул": "offer_id", "Оплачено покупателем": "paid_total",
    "Код валюты покупателя": "currency", "Количество": "quantity", "Кластер отгрузки": "cluster_from",
    "Кластер доставки": "cluster_to", "Склад отгрузки": "warehouse_name", "Регион доставки": "region",
    "Город доставки": "city", "Способ доставки": "delivery_method", "Сегмент клиента": "client_segment",
    "Юридическое лицо": "is_legal", "Способ оплаты": "payment_method",
}
NUM = {"tariff_base", "paid_total", "quantity"}


def _num(v):
    v = (v or "").strip().replace(" ", "").replace(" ", "")
    if not v:
        return None
    try:
        return float(v.replace(",", "."))
    except ValueError:
        return None


def parse_csv(shop, data, seen_at=None):
    """Байты CSV отчёта → строки hist_fbo_report. seen_at — момент загрузки: у строк с оплатой он попадает
    в paid_first_seen_at (в базе остаётся первое значение — по нему считается задержка оплаты)."""
    seen_at = seen_at or config.iso(config.now_utc())
    text = data.decode("utf-8-sig", "replace") if isinstance(data, bytes) else data
    sample = text[:4096]
    delim = ";" if sample.count(";") >= sample.count(",") else ","
    out = {}
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    positions = {col: i for i, col in enumerate(next(reader, []))}
    fields = [(positions[col], f) for col, f in COLS.items() if col in positions]
    template = dict.fromkeys(COLS.values())
    template["shop"] = shop
    for row in reader:
        r = template.copy()
        for i, f in fields:
            v = row[i].strip() if i < len(row) else ""
            r[f] = _num(v) if f in NUM else (v or None)
        r["sku"] = intv(r["sku"])
        if not r["posting_number"] or not r["sku"]:
            continue
        r["is_legal"] = None if r["is_legal"] is None else (1 if r["is_legal"].lower() in ("да", "yes", "true") else 0)
        q = r["quantity"] or 1
        r["customer_price"] = round(r["paid_total"] / q, 2) if r["paid_total"] else None
        r["date_msk"] = _msk_day(r["processed_at"])     # в отчёте время уже московское
        key = (r["posting_number"], r["sku"])
        if key in out and out[key]["paid_total"] and r["paid_total"]:   # одна позиция двумя строками — сложить
            out[key]["paid_total"] += r["paid_total"]
            out[key]["quantity"] = (out[key]["quantity"] or 0) + (r["quantity"] or 0)
            q = out[key]["quantity"] or 1
            out[key]["customer_price"] = round(out[key]["paid_total"] / q, 2)
        else:
            out[key] = r
    for r in out.values():
        r["paid_first_seen_at"] = seen_at if r["paid_total"] else None
    return list(out.values())


def _msk_day(v):
    """«Принят в обработку» в отчёте — время по Москве: «2026-12-01 23:30:00» или «01.12.2026 23:30» → 2026-12-01."""
    s = (v or "").strip()
    if len(s) >= 10 and s[2] == "." and s[5] == ".":
        return "%s-%s-%s" % (s[6:10], s[3:5], s[:2])
    return s[:10] or None


def _pct(base, paid):
    if not base or paid is None:
        return None
    return round((base - paid) / base * 100, 2)


def apply_to_orders(shop, date_from=None, days=None):
    """«Оплачено покупателем» → hist_posting_item.customer_price и скидки; итог по отправлению — в hist_posting.
    Вызывается после загрузки отчёта и после каждого сбора заказов (тот перезаписывает строки без цены покупателя).
    → самая ранняя дата заказа, у которой что-то поменялось (для пересчёта витрины); все такие даты — в days."""
    args = [shop]
    cond = ""
    if date_from:
        cond = " AND i.date_msk >= ?"
        args.append(date_from)
    con = db.connect()
    first, count = None, 0
    # Временная таблица фиксирует список до обновления исходных строк.
    # SQLite при необходимости выгружает её на диск. Память Python ограничена одной пачкой.
    with db.transaction(con):
        con.execute("DROP TABLE IF EXISTS temp.fbo_changes")
        con.execute("""CREATE TEMP TABLE fbo_changes AS
                       SELECT i.posting_number, i.sku, i.date_msk, i.price, i.old_price, r.customer_price AS cp
                       FROM hist_posting_item i JOIN hist_fbo_report r
                         ON r.shop=i.shop AND r.posting_number=i.posting_number AND r.sku=i.sku
                       WHERE i.shop=? AND r.customer_price > 0
                       AND (i.customer_price IS NULL OR ABS(i.customer_price-r.customer_price)>=0.005)""" + cond, args)
        cur = con.execute("SELECT * FROM fbo_changes ORDER BY posting_number")
        while True:
            db.checkpoint()
            batch = cur.fetchmany(500)
            if not batch:
                break
            for r in batch:
                if r["date_msk"] and (first is None or r["date_msk"] < first):
                    first = r["date_msk"]
                if days is not None:
                    days.add(r["date_msk"])
            con.executemany("""UPDATE hist_posting_item SET customer_price=?, ozon_discount_pct=?, buyer_discount_pct=?,
                               customer_price_source='fbo_report' WHERE shop=? AND posting_number=? AND sku=?""",
                            ((r["cp"], _pct(r["price"], r["cp"]), _pct(r["old_price"], r["cp"]),
                              shop, r["posting_number"], r["sku"]) for r in batch))
            count += len(batch)
            part = list({r["posting_number"] for r in batch})
            totals = db.rows("""SELECT posting_number, SUM(customer_price*quantity) paid, SUM(price*quantity) base
                                FROM hist_posting_item WHERE shop=? AND customer_price>0 AND price>0
                                AND posting_number IN (%s) GROUP BY posting_number""" % ",".join("?" * len(part)),
                             [shop] + part)
            con.executemany("UPDATE hist_posting SET customer_amount=?, ozon_discount_pct=? WHERE shop=? AND posting_number=?",
                            ((round(p["paid"], 2), _pct(p["base"], p["paid"]), shop, p["posting_number"]) for p in totals))
        con.execute("DROP TABLE temp.fbo_changes")
    log.info("%s: цена покупателя из отчёта ЛК — %d позиций заказов", shop, count)
    return first


def _first_done(shop):
    return bool(db.rows("SELECT 1 FROM run_methods WHERE shop=? AND collector='fbo_report' AND status='ok' LIMIT 1",
                        (shop,)))


def _report(ctx, start, end):
    timeout = FRESH_TIMEOUT if ctx.extra.get("fresh") else EXPORT_TIMEOUT if ctx.extra.get("export") else WAIT_TIMEOUT
    r = ctx.seller.post("/v1/report/postings/create", {
        "filter": {"processed_at_from": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "processed_at_to": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "delivery_schema": ["fbo"]},
        "language": "DEFAULT"})
    code = (r.get("result") or {}).get("code") or r.get("code")
    if not code:
        raise ApiError(0, "Озон не вернул код отчёта", "/v1/report/postings/create", r)
    waited, i = 0, 0
    while True:
        info = ctx.seller.post("/v1/report/info", {"code": code}).get("result") or {}
        st = (info.get("status") or "").lower()
        if st == "success" and info.get("file"):
            return ctx.seller.download(info["file"])
        if st == "failed":
            raise ApiError(0, "Озон не сформировал отчёт: %s" % (info.get("error") or "ошибка"), "/v1/report/info")
        if waited >= timeout:
            raise ApiError(0, "отчёт %s не готов за %d с" % (code, timeout), "/v1/report/info")
        pause = min(15, 2 + i)           # спрашивать, готов ли отчёт, дёшево: реже — дольше ждать готовый
        ctx.seller.sleep(pause)
        waited += pause
        i += 1


@register(name="fbo_report", title="Заказы со склада Ozon (отчёт ЛК: сколько заплатил покупатель)", group="orders",
          kind="history", schedule="daily", order=31, tables=["hist_fbo_report"])
def run(ctx):
    to = config.now_utc()
    if ctx.extra.get("date_from"):
        from datetime import date
        days = (to.date() - date.fromisoformat(ctx.extra["date_from"][:10])).days + 1
    elif ctx.extra.get("fresh"):            # просьба «Поставок» (fresh.py): только сколько платят сейчас
        from ..fresh import REPORT_DAYS
        days = REPORT_DAYS
    elif _first_done(ctx.code):
        days = max(int(ctx.settings["history_days"]), REFETCH_DAYS) + 1
        if ctx.extra.get("short") and days == WINDOW + 1:
            days = WINDOW       # ежечасно — один отчёт; второй, за один лишний день, собирает ежедневный сбор
    else:
        days = FIRST_DAYS
    start = to - timedelta(days=min(days, FIRST_DAYS))
    window, n = WINDOW, 0
    # от свежих дат к старым: если Озон не отдаст старый период, свежие данные уже будут
    end, waited = to, False
    span = max((to - start).total_seconds(), 1)
    while end > start:
        step(ctx, (to - end).total_seconds(), span, "отчёт ЛК по заказам: %s…%s" % (
            max(start, end - timedelta(days=window)).strftime("%d.%m.%Y"), end.strftime("%d.%m.%Y")))
        a = max(start, end - timedelta(days=window))
        try:
            data = _report(ctx, a, end)
            if not waited and getattr(ctx, "wait", None):
                # Озон готовит отчёт, пока загружаются заказы (runner.EARLY); записывать — после них
                step(ctx, None, None, "отчёт ЛК готов, жду загрузку заказов")
                ctx.wait("postings")
                waited = True
            n += db.upsert("hist_fbo_report", parse_csv(ctx.code, data))
        except ApiError as e:
            msg = str(e.message).lower()
            if e.status == 400 and window > 1 and any(w in msg for w in ("range", "interval", "period", "days")):
                window = max(1, window // 2)
                log.info("%s: Озон не принял период отчёта заказов, уменьшаю до %d дн", ctx.code, window)
                continue
            raise
        end = a
    days = set()
    first = apply_to_orders(ctx.code, (start - timedelta(days=1)).strftime("%Y-%m-%d") if ctx.extra.get("fresh") else None, days)
    dirty(ctx, days)
    if not ctx.extra.get("short"):
        mart_from(ctx, first)
    return n
