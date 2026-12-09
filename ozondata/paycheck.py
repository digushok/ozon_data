"""Как измеряется «оплата покупателя»: сверка источников и задержка появления цены покупателя.

python -m ozondata paycheck [--shop M1] — отчёт в Markdown по уже собранному (ничего не запрашивает у Озона).

1. Источники цены покупателя по одним и тем же отправлениям (posting_number + SKU):
   - hist_fbo_report.customer_price — «Оплачено покупателем» из отчёта «Заказы со склада Ozon», за 1 шт;
   - hist_posting_item.customer_price — переносится из отчёта (API заказов этого поля не отдаёт), должно совпадать;
   - hist_accrual kind=sale_price — «Цена покупателя» в начислениях (/v1/finance/accrual/by-day), приходит после
     доставки; там же bonus («Начислено баллов за скидки») и coinvestment («Начислено по программе партнёров»).
   Разница «цена в начислениях − оплачено в отчёте» и её связь с баллами показывают, входят ли баллы Озона
   и программы партнёров в «Оплачено покупателем».
2. Задержка: через сколько дней после заказа появляется «Оплачено покупателем» (hist_fbo_report.paid_first_seen_at,
   с версии 1.4.0) и цена покупателя в начислениях (первая дата начисления sale_price). Для отчёта берутся только
   строки, которые программа увидела не позже следующего дня после заказа, иначе задержкой посчиталась бы
   первая загрузка истории.
"""
from collections import Counter, defaultdict
from datetime import date

from . import db
from .perfreport import ru_date


def _q(vals, p):
    v = sorted(vals)
    if not v:
        return None
    return v[min(len(v) - 1, int(p * (len(v) - 1) + 0.5))]


def _days(a, b):
    try:
        return (date.fromisoformat(b) - date.fromisoformat(a)).days
    except (TypeError, ValueError):
        return None


def compare(shop):
    """Сверка цены покупателя из отчёта ЛК, из заказов и из начислений."""
    out = {}
    rows = db.rows("""SELECT i.customer_price a, r.customer_price b FROM hist_posting_item i
                      JOIN hist_fbo_report r ON r.shop=i.shop AND r.posting_number=i.posting_number AND r.sku=i.sku
                      WHERE i.shop=? AND r.customer_price > 0""", (shop,))
    same = sum(1 for r in rows if r["a"] is not None and abs(r["a"] - r["b"]) < 0.01)
    out["report_vs_orders"] = {"rows": len(rows), "equal": same,
                               "orders_empty": sum(1 for r in rows if r["a"] is None)}
    acc = defaultdict(lambda: {"sale_price": 0.0, "bonus": 0.0, "coinvestment": 0.0, "qty": 0.0, "n": 0})
    for r in db.rows("""SELECT unit_number, sku, kind, quantity, amount FROM hist_accrual
                        WHERE shop=? AND kind IN ('sale_price', 'bonus', 'coinvestment') AND unit_number IS NOT NULL""",
                     (shop,)):
        a = acc[(r["unit_number"], str(r["sku"]))]
        a[r["kind"]] += r["amount"] or 0
        if r["kind"] == "sale_price":
            a["qty"] = max(a["qty"], r["quantity"] or 0)
            a["n"] += 1
    diffs, with_bonus, bonus_explains = [], 0, 0
    n = 0
    for r in db.rows("""SELECT posting_number, sku, quantity, customer_price FROM hist_fbo_report
                        WHERE shop=? AND customer_price > 0""", (shop,)):
        a = acc.get((r["posting_number"], str(r["sku"])))
        if not a or not a["sale_price"] or a["sale_price"] <= 0 or a["n"] != 1:
            continue          # продажа и возврат в одном начислении или нет продажи — не сравниваем
        n += 1
        # sale_price в начислении — за штуку (так в документации: «Цена покупателя»); если не похоже — делим на штуки
        sp = a["sale_price"]
        q = a["qty"] or r["quantity"] or 1
        if q > 1 and abs(sp / q - r["customer_price"]) < abs(sp - r["customer_price"]):
            sp = sp / q
        d = round(sp - r["customer_price"], 2)
        diffs.append(d)
        if abs(a["bonus"]) > 0.005 or abs(a["coinvestment"]) > 0.005:
            with_bonus += 1
            extra = (abs(a["bonus"]) + abs(a["coinvestment"])) / q
            if abs(abs(d) - extra) <= max(1.0, 0.02 * r["customer_price"]):
                bonus_explains += 1
    out["report_vs_accruals"] = {
        "rows": n, "equal_1rub": sum(1 for d in diffs if abs(d) <= 1),
        "diff_median": _q(diffs, 0.5), "diff_p10": _q(diffs, 0.1), "diff_p90": _q(diffs, 0.9),
        "with_points_or_partner": with_bonus, "diff_equals_points": bonus_explains}
    return out


def delay(shop):
    """Через сколько дней после заказа появляется цена покупателя: в отчёте ЛК и в начислениях."""
    lag_report, never = [], 0
    for r in db.rows("""SELECT date_msk, first_seen_at, paid_first_seen_at, status FROM hist_fbo_report
                        WHERE shop=? AND first_seen_at IS NOT NULL AND date_msk IS NOT NULL""", (shop,)):
        seen = _days(r["date_msk"], ru_date(r["first_seen_at"]))
        if seen is None or seen > 1:
            continue          # строку впервые увидели при загрузке истории — задержку не знаем
        if r["paid_first_seen_at"]:
            lag_report.append(_days(r["date_msk"], ru_date(r["paid_first_seen_at"])))
        elif "отмен" not in (r["status"] or "").lower():
            never += 1
    first_acc = {}
    for r in db.rows("""SELECT unit_number, MIN(date_msk) d FROM hist_accrual WHERE shop=? AND kind='sale_price'
                        AND amount > 0 GROUP BY unit_number""", (shop,)):
        first_acc[r["unit_number"]] = r["d"]
    lag_acc = []
    for r in db.rows("""SELECT posting_number, date_msk FROM hist_posting WHERE shop=? AND scheme='FBO'
                        AND date_msk IS NOT NULL""", (shop,)):
        d = first_acc.get(r["posting_number"])
        if d:
            lag_acc.append(_days(r["date_msk"], d))

    def dist(v):
        v = [x for x in v if x is not None]
        c = Counter(min(x, 15) for x in v)
        return {"n": len(v), "median": _q(v, 0.5), "p90": _q(v, 0.9),
                "by_day": {("15+" if k == 15 else str(k)): c[k] for k in sorted(c)}}
    return {"report": dict(dist(lag_report), not_yet=never), "accruals": dist(lag_acc)}


def markdown(shop):
    c, d = compare(shop), delay(shop)
    ro, ra = c["report_vs_orders"], c["report_vs_accruals"]
    lines = ["## Оплата покупателя — магазин %s" % shop, "",
             "### Сверка источников", "",
             "| Сравнение | Строк | Результат |", "|---|---|---|",
             "| hist_posting_item.customer_price = hist_fbo_report.customer_price | %d | совпало %d, в заказах пусто %d |"
             % (ro["rows"], ro["equal"], ro["orders_empty"]),
             "| «Цена покупателя» в начислениях − «Оплачено покупателем» в отчёте | %d | в пределах 1 ₽: %d; медиана %s ₽, "
             "10–90%%: %s … %s ₽ |" % (ra["rows"], ra["equal_1rub"], ra["diff_median"], ra["diff_p10"], ra["diff_p90"]),
             "| …из них с баллами за скидки или партнёрскими программами | %d | разница ≈ баллам: %d |"
             % (ra["with_points_or_partner"], ra["diff_equals_points"]), "",
             "### Задержка появления цены покупателя (дней от заказа)", "",
             "| Источник | Строк | Медиана | 90-й перцентиль | По дням | Ещё нет |", "|---|---|---|---|---|---|"]
    for name, k in (("Отчёт «Заказы со склада Ozon» (Оплачено покупателем)", "report"),
                    ("Начисления: первая продажа (sale_price)", "accruals")):
        x = d[k]
        lines.append("| %s | %d | %s | %s | %s | %s |" % (
            name, x["n"], x["median"], x["p90"], ", ".join("%s: %d" % kv for kv in x["by_day"].items()) or "—",
            x.get("not_yet", "—")))
    return "\n".join(lines) + "\n"
