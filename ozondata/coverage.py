"""Покрытие источников: по каким дням данные есть, где законный ноль, а где пропуск.

Таблица source_observation (пишет runner.observe): магазин × сборщик × слот → data / empty / missing / no_access /
not_configured. День = лучший из его слотов (data > empty > no_access > not_configured > missing).
Потребители (ozon_ml, выгрузки) по ней отличают «не собрано» от «не было продаж или акции»:
в день со статусом empty ноль в витрине настоящий, в день missing/no_access — наблюдения нет.
"""
from datetime import date, timedelta

from . import config, db

LABELS = {"data": "есть", "empty": "успешно, пусто", "missing": "пропуск", "no_access": "нет доступа",
          "not_configured": "ключи не заданы"}
RANK = {"data": 5, "empty": 4, "no_access": 3, "not_configured": 2, "missing": 1}
OK = ("data", "empty")


def day_status(shop, collector):
    """{день: статус дня} по записанным наблюдениям."""
    out = {}
    for r in db.rows("""SELECT date_msk, status FROM source_observation WHERE shop=? AND collector=?""",
                     (shop, collector)):
        d, st = r["date_msk"], r["status"]
        if d not in out or RANK.get(st, 0) > RANK.get(out[d], 0):
            out[d] = st
    return out


def summary(shop, today=None):
    """По каждому источнику магазина: с какой даты, сколько дней, из них есть / успешно, пусто / пропуск /
    нет доступа. Пропуск — и день, когда источник упал, и день без наблюдения вовсе (программа не запускалась)."""
    today = today or config.now_msk().date().isoformat()
    out = []
    names = [r["collector"] for r in db.rows(
        "SELECT DISTINCT collector FROM source_observation WHERE shop=? ORDER BY collector", (shop,))]
    for name in names:
        days = day_status(shop, name)
        first = min(days)
        n = (date.fromisoformat(today) - date.fromisoformat(first)).days + 1
        cnt = {k: 0 for k in RANK}
        for i in range(max(n, 0)):
            d = (date.fromisoformat(first) + timedelta(days=i)).isoformat()
            cnt[days.get(d, "missing")] += 1
        ok = [d for d, s in days.items() if s in OK]
        out.append({"collector": name, "first_date": first, "last_ok_date": max(ok) if ok else None, "days": n,
                    "days_data": cnt["data"], "days_empty": cnt["empty"], "days_missing": cnt["missing"],
                    "days_no_access": cnt["no_access"], "days_not_configured": cnt["not_configured"],
                    "last_status": days[max(days)]})
    return out
