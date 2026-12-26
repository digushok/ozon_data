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
    return "1:" + hashlib.sha256(json.dumps(spec).encode()).hexdigest()


def read(shop, start, end):
    """Только маленькие готовые строки. Никакого чтения hist_accrual."""
    totals = defaultdict(float)
    pending = 0
    sig = signature()
    for r in db.stream("""SELECT totals_json, totals_key, revision, collected_at, mart_pending
                          FROM fin_days WHERE shop=? AND date_msk BETWEEN ? AND ? ORDER BY date_msk""",
                       (shop, start, end)):
        tag = r["revision"] or r["collected_at"] or ""
        if r["mart_pending"] or not r["totals_json"] or r["totals_key"] != sig + ":" + tag:
            pending += 1
            continue
        for key, amount in json.loads(r["totals_json"]).items():
            totals[key] += amount
    return (None if pending else totals), pending


def missing(shop, sig):
    return db.rows("""SELECT date_msk, COALESCE(NULLIF(revision,''),collected_at,'') AS tag
                      FROM fin_days WHERE shop=? AND
                      (totals_json IS NULL OR totals_key IS NULL OR
                       totals_key != ? || COALESCE(NULLIF(revision,''),collected_at,''))
                      ORDER BY date_msk DESC LIMIT 8""", (shop, sig + ":"))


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
    from . import runner
    while not stop.is_set():
        wake.clear()
        retry = False
        try:
            sig = signature()
            for item in shops.all_shops():
                shop = item["code"]
                if runner.busy_shops():
                    retry = True
                    break
                batch = missing(shop, sig)
                retry |= len(batch) == 8
                for row in batch:
                    if stop.wait(.25):
                        return
                    if runner.busy_shops() or not prepare(shop, row, sig):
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