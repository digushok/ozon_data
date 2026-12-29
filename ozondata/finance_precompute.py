"""Фоновая подготовка отчёта. Один поток на все магазины."""
import hashlib
import json
import logging
import threading
from collections import defaultdict

from . import db, finance, shops

log = logging.getLogger(__name__)
wake = threading.Event()


def signature():
    # Увеличить номер при изменении правил разбора начислений.
    spec = sorted((str(k), v.get("name"), v.get("description"))
                  for k, v in finance.types().items())
    return "2:" + hashlib.sha256(json.dumps(spec).encode()).hexdigest()


def read(shop, start, end, skip=()):
    """Только маленькие готовые строки. Никакого чтения hist_accrual.

    → (суммы или None, сколько дней ещё не готово, сколько дней — по прошлой загрузке). День, который Озон прислал
    заново, до пересчёта витрины показывается по прошлой загрузке: её же помнит и витрина."""
    totals = defaultdict(float)
    pending = old = 0
    sig = signature()
    for r in db.stream("""SELECT date_msk, totals_json, totals_key, revision, collected_at, mart_pending
                          FROM fin_days WHERE shop=? AND date_msk BETWEEN ? AND ? ORDER BY date_msk""",
                       (shop, start, end)):
        if r["date_msk"] in skip:
            continue
        tag = r["revision"] or r["collected_at"] or ""
        if not r["totals_json"] or not (r["totals_key"] or "").startswith(sig + ":"):
            pending += 1
            continue
        old += bool(r["mart_pending"] or r["totals_key"] != sig + ":" + tag)
        for key, amount in json.loads(r["totals_json"]).items():
            totals[key] += amount
    return (None if pending else totals), pending, old


def not_in_mart(shop, start, end):
    """Дни, загруженные впервые и ещё не попавшие в витрину: без себестоимости прибыль была бы завышена."""
    return {r["date_msk"] for r in db.rows(
        """SELECT f.date_msk FROM fin_days f WHERE f.shop=? AND f.date_msk BETWEEN ? AND ? AND f.mart_pending=1
           AND NOT EXISTS (SELECT 1 FROM mart_daily_sku m WHERE m.shop=f.shop AND m.date_msk=f.date_msk
                           AND m.fin_payout IS NOT NULL)""", (shop, start, end))}


def missing(shop, sig):
    """Дни без итогов и дни с новой загрузкой. Новая загрузка — после витрины: иначе суммы новые, прибыль старая."""
    return db.rows("""SELECT date_msk, COALESCE(NULLIF(revision,''),collected_at,'') AS tag
                      FROM fin_days WHERE shop=? AND
                      (totals_json IS NULL OR totals_key IS NULL OR substr(totals_key, 1, ?) != ? OR
                       (COALESCE(mart_pending, 0)=0 AND
                        totals_key != ? || COALESCE(NULLIF(revision,''),collected_at,'')))
                      ORDER BY date_msk DESC LIMIT 8""", (shop, len(sig) + 1, sig + ":", sig + ":"))


def prepare(shop, row, sig):
    day = row["date_msk"]
    with db.heavy():
        if signature() != sig:
            return False
        with finance._summary_lock:
            amounts = finance._totals(shop, day, day, finance.types())
        encoded = json.dumps(amounts, allow_nan=False, separators=(",", ":"))
        c = db.connect()
        with db.transaction(c):
            if signature() != sig:
                return False
            # При повторной загрузке не записывать старый результат поверх нового.
            changed = c.execute("""UPDATE fin_days SET totals_json=?, totals_key=?
                                   WHERE shop=? AND date_msk=?
                                   AND COALESCE(NULLIF(revision,''),collected_at,'')=?""",
                                (encoded, sig + ":" + row["tag"], shop, day, row["tag"]))
            return changed.rowcount == 1


def run(stop):
    """Идёт и во время сбора: сбор бывает долгим, а отчёт нужен сразу. Тяжёлое — по одному (db.heavy)."""
    while not stop.is_set():
        wake.clear()
        retry = False
        try:
            sig = signature()
            for item in shops.all_shops():
                shop = item["code"]
                batch = missing(shop, sig)
                retry |= len(batch) == 8
                for row in batch:
                    if stop.wait(.25):
                        return
                    if not prepare(shop, row, sig):
                        retry = True
                        break
        except Exception:
            log.exception("Не удалось подготовить дневные итоги финансов")
            retry = True
            if stop.wait(30):
                return
        finally:
            db.close_all()
        wake.wait(3 if retry else 6 * 3600)