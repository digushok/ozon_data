"""Запуск сборщиков: магазины × сборщики, ошибка одного не останавливает остальные.

В конце — короткий отчёт: что собрано, сколько строк, что упало и почему (таблицы runs, run_methods
и журнал logs/app.log).
"""
import logging
import threading
import time
import traceback
from dataclasses import dataclass, field

from . import collectors, config, db, progress, shops
from .clients import PerformanceClient, SellerClient, WbClient
from .http import ApiError

log = logging.getLogger("ozondata.runner")

LIVE_EVERY = 300   # с: пока идёт сбор, витрина (графики) пересчитывается за уже загруженное
# у каждого магазина свой замок: один магазин не собирается дважды одновременно (лимиты Озона — по ключу),
# а разные магазины (у них разные ключи) можно собирать одновременно, хоть кнопкой, хоть по расписанию
_shop_locks = {}
_locks_guard = threading.Lock()
_runs = {}                       # run_id → коды магазинов, идущие сейчас запуски
CURRENT = {"run_id": None, "what": None, "shop": None, "collector": None, "started_at": None, "active": {}}
_cur_lock = threading.Lock()


def _lock_of(code):
    with _locks_guard:
        return _shop_locks.setdefault(code, threading.Lock())


def busy_shops():
    """Магазины, у которых сейчас идёт сбор."""
    with _locks_guard:
        return sorted(c for c, l in _shop_locks.items() if l.locked())


def is_busy(shop_arg="all"):
    """Занят ли хоть один из магазинов запуска."""
    busy = set(busy_shops())
    return [s["code"] for s in shops.resolve(shop_arg) if s["code"] in busy]


def current():
    with _cur_lock:
        return dict(CURRENT, active=dict(CURRENT.get("active") or {}))


def _guard(fn, shop):
    try:
        fn(shop)
    except Exception:
        log.error("Сбор %s прервался:\n%s", shop["code"], traceback.format_exc())


@dataclass
class Ctx:
    shop: dict
    code: str
    run_id: int
    seller: SellerClient
    perf: PerformanceClient
    slot: str
    snapshot_at: str
    date_msk: str
    settings: dict
    extra: dict = field(default_factory=dict)
    wb: object = None          # открытая карточка WB (сборщики с api='wb_public')

    def step(self, done=None, total=None, text=""):
        """Ход внутри сборщика для шкалы: done из total (дней, окон отчёта) и/или подпись."""
        progress.sub(self.code, done, total, text)


def slot_of(dt_msk, every_hours):
    """Плановый слот, к которому относится момент: 07:40 при шаге 3 ч → 06:00."""
    h = (dt_msk.hour // every_hours) * every_hours
    return dt_msk.replace(hour=h, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")


def run(shop_arg="all", what="all", trigger="manual", slot=None, schedule=None, opener=None, sleep=time.sleep,
        extra=None):
    """Собрать данные. Возвращает словарь-отчёт. schedule='prices'|'daily' — только сборщики этого расписания."""
    codes = sorted({s["code"] for s in shops.resolve(shop_arg)})
    locks = [_lock_of(c) for c in codes]       # по порядку кодов — без взаимной блокировки двух запусков
    for lk in locks:
        lk.acquire()
    try:
        return _run(shop_arg, what, trigger, slot, schedule, opener, sleep, extra or {})
    finally:
        for c in codes:
            progress.end(c)           # сбор упал посреди — шкала этого магазина не остаётся висеть
        for lk in reversed(locks):
            lk.release()


def _run(shop_arg, what, trigger, slot, schedule, opener, sleep, extra):
    cfg = config.settings()
    shops.sync_dim()            # код → название для соседних программ (и для старых установок после обновления)
    targets = shops.resolve(shop_arg)
    chosen = collectors.select(what, schedule)
    started = config.now_utc()
    now_msk = config.now_msk()
    slot = slot or slot_of(now_msk, cfg["price_every_hours"])
    run_id = db.insert("runs", {"trigger": trigger, "what": what if what else "all",
                                "shops": ",".join(s["code"] for s in targets),
                                "started_at": config.iso(started), "status": "running"})
    with _cur_lock:
        _runs[run_id] = [s["code"] for s in targets]
        CURRENT.update(run_id=run_id, what=what, started_at=config.iso(started))
    log.info("Запуск %s: магазины %s, сборщики %s", run_id, [s["code"] for s in targets],
             [c.name for c in chosen])
    report = {s["code"]: [] for s in targets}
    mart_from = {}
    ctxs = {}

    def one_shop(shop):
        caps = shop.get("caps") or {}
        seller = SellerClient(shop, run_id, opener=opener, sleep=sleep)
        perf = PerformanceClient(shop, run_id, opener=opener, sleep=sleep)
        ctx = Ctx(shop, shop["code"], run_id, seller, perf, slot, config.iso(config.now_utc()),
                  now_msk.strftime("%Y-%m-%d"), cfg, dict(extra))
        ctx.wb = WbClient(shop, run_id, opener=opener, sleep=sleep)
        ctxs[shop["code"]] = ctx
        progress.begin(shop["code"], [(c.name, c.title) for c in chosen],
                       requests=lambda: seller.counter.n + perf.counter.n + ctx.wb.counter.n)
        for c in chosen:
            progress.step_start(shop["code"], c.name)
            with _cur_lock:
                CURRENT["active"][shop["code"]] = c.name
                CURRENT.update(shop=shop["code"], collector=c.name)
            client = {"performance": perf, "wb_public": ctx.wb}.get(c.api, seller)
            before = client.counter.n
            t0 = time.monotonic()
            row = {"run_id": run_id, "shop": shop["code"], "collector": c.name,
                   "started_at": config.iso(config.now_utc()), "rows": 0, "error": None}
            if not client.configured:
                row.update(status="skipped", error="ключи не заданы")
            elif c.needs and caps and not caps.get(c.needs):
                row.update(status="skipped", error="нет доступа (%s) — по итогам проверки доступа" % c.needs,
                           no_access=True)
            else:
                try:
                    row["rows"] = int(c.run(ctx) or 0)
                    row["status"] = "ok"
                except ApiError as e:
                    row.update(status="skipped" if e.no_access else "error", error=str(e)[:1000],
                               no_access=e.no_access)
                    log.warning("%s/%s: %s", shop["code"], c.name, e)
                except Exception as e:  # сборщик упал — остальные продолжают
                    row.update(status="error", error=("%s: %s" % (type(e).__name__, e))[:1000])
                    log.error("%s/%s упал:\n%s", shop["code"], c.name, traceback.format_exc())
            row["requests"] = client.counter.n - before
            row["seconds"] = round(time.monotonic() - t0, 2)
            row["outcome"] = outcome_of(row)
            if row["status"] != "ok":
                row["rows"] = None          # сборщик не отработал — это не «0 строк» (например, 0 отзывов)
            db.upsert("run_methods", [row])
            observe(ctx, c, row)
            report[shop["code"]].append(row)
            progress.step_end(shop["code"], c.name)
        with _cur_lock:
            CURRENT["active"].pop(shop["code"], None)
        # сборщик может попросить пересчитать витрину с более ранней даты (первая загрузка заказов за год)
        mart_from[shop["code"]] = ctx.extra.get("mart_from") or extra.get("date_from")
        progress.to_finish(shop["code"], long_mart=_long_mart(mart_from[shop["code"]], cfg))

    # пока идёт долгий сбор (догрузка года), графики заполняются по ходу: раз в LIVE_EVERY с
    # витрина пересчитывается за уже загруженные дни; в конце — как обычно, полностью
    stop = threading.Event()

    def live():
        from . import mart
        while not stop.wait(LIVE_EVERY):
            for code, ctx in list(ctxs.items()):
                if stop.is_set():
                    return
                try:
                    t0 = time.monotonic()
                    mart.rebuild(code, ctx.extra.get("mart_from") or extra.get("date_from"))
                    log.info("%s: витрина пересчитана по ходу сбора (%.0f с)", code, time.monotonic() - t0)
                except Exception:
                    log.warning("%s: витрина по ходу сбора не пересчиталась:\n%s", code, traceback.format_exc())
    live_t = threading.Thread(target=live, daemon=True, name="mart-live")
    live_t.start()

    # магазины собираются параллельно: у каждого свои ключи и свои лимиты Озона
    try:
        if len(targets) == 1:
            one_shop(targets[0])
        else:
            threads = [threading.Thread(target=_guard, args=(one_shop, s), name="collect-" + s["code"])
                       for s in targets]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
    finally:
        stop.set()
        live_t.join()
    report = [r for s in targets for r in report[s["code"]]]
    from . import mart
    from . import rfbs
    for shop in targets:
        code = shop["code"]
        long_mart = _long_mart(mart_from.get(code), cfg)
        progress.step_start(code, "rfbs")
        try:      # rFBS не учитываем: отметить товары «только rFBS» и убрать уже собранное по ним
            rfbs.refresh(code)
            rfbs.purge(code)
        except Exception:
            log.error("%s: не удалось убрать данные rFBS:\n%s", code, traceback.format_exc())
        progress.step_end(code, "rfbs")
        mk = "mart_long" if long_mart else "mart"
        progress.step_start(code, mk)
        try:
            mart.rebuild(code, mart_from.get(code))
        except Exception:
            log.error("Витрина %s не пересчиталась:\n%s", code, traceback.format_exc())
        progress.step_end(code, mk)
        progress.step_start(code, "derived")
        derived(code)
        progress.step_end(code, "derived")
        progress.end(code)
    errors = [r for r in report if r["status"] == "error"]
    oks = [r for r in report if r["status"] == "ok"]
    status = "ok" if not errors else ("partial" if oks else "error")
    summary = summarize(report)
    db.update("runs", {"run_id": run_id}, {"finished_at": config.iso(config.now_utc()), "status": status,
                                           "summary": summary})
    with _cur_lock:
        _runs.pop(run_id, None)
        for s in targets:
            CURRENT["active"].pop(s["code"], None)
        if not _runs:                 # другой запуск (другого магазина) ещё идёт — его состояние не трогаем
            CURRENT.update(run_id=None, shop=None, collector=None, what=None, started_at=None, active={})
    log.info("Запуск %s закончен (%s):\n%s", run_id, status, summary)
    return {"run_id": run_id, "status": status, "slot": slot, "items": report, "summary": summary}


def outcome_of(row):
    """Итог сборщика: data / empty / no_access / not_configured / error (см. run_methods.outcome)."""
    if row["status"] == "ok":
        return "data" if row.get("rows") else "empty"
    if row["status"] == "skipped":
        return "no_access" if row.get("no_access") else "not_configured"
    return "error"


OBS = {"data": "data", "empty": "empty", "no_access": "no_access", "not_configured": "not_configured",
       "error": "missing"}


def observe(ctx, c, row):
    """Наблюдение источника в слоте (source_observation). Повтор слота обновляет строку; успешное наблюдение
    ошибкой повтора не затирается — данные этого слота уже записаны."""
    st = OBS[row["outcome"]]
    have = db.rows("SELECT status FROM source_observation WHERE shop=? AND collector=? AND slot=?",
                   (ctx.code, c.name, ctx.slot))
    if have and have[0]["status"] in ("data", "empty") and st not in ("data", "empty"):
        return
    db.upsert("source_observation", [{
        "shop": ctx.code, "collector": c.name, "slot": ctx.slot, "date_msk": ctx.slot[:10], "status": st,
        "rows": row["rows"] if st in ("data", "empty") else None, "run_id": ctx.run_id,
        "error": row.get("error") if st not in ("data", "empty") else None,
        "observed_at": config.iso(config.now_utc())}])


def _long_mart(mart_from, cfg):
    """Витрина пересчитывается дальше обычного окна (первая загрузка года) — на шкале это отдельный долгий шаг."""
    if not mart_from:
        return False
    try:
        from datetime import date
        days = (config.now_msk().date() - date.fromisoformat(str(mart_from)[:10])).days
    except ValueError:
        return False
    return days > int(cfg.get("history_days") or 30) + 10


def derived(code):
    """Журнал событий, скидка Озона, поставки (остаток после приёмки), уведомления о рекламе — по уже собранному (после витрины: ДРР в событиях рекламы берётся из неё)."""
    from . import adalert, discount, events, finance, supply
    try:      # себестоимость из ЛК (net_price в снимке цен) поменялась — пересчитать прибыль за все дни
        if finance.sync_cabinet_costs(code):
            finance.rebuild_mart(code)
    except Exception:
        log.error("%s: себестоимость из ЛК не обновилась:\n%s", code, traceback.format_exc())
    for name, fn in (("журнал событий", events.rebuild), ("скидка Озона", discount.rebuild),
                     ("поставки: приёмка и остаток", supply.rebuild),
                     ("реклама: резкий рост расхода", adalert.rebuild)):
        try:
            fn(code)
        except Exception:
            log.error("%s: %s не пересчитался:\n%s", code, name, traceback.format_exc())


def summarize(report):
    lines = []
    for r in report:
        r = dict(r, shop=shops.label(r["shop"]))
        if r["status"] == "ok":
            lines.append("✓ %s %s: %d строк%s, %d запросов, %.0f с" % (
                r["shop"], r["collector"], r["rows"], " (успешно, пусто)" if not r["rows"] else "",
                r["requests"], r["seconds"]))
        elif r.get("outcome") == "no_access":
            lines.append("– %s %s: нет доступа — %s" % (r["shop"], r["collector"], r["error"]))
        elif r["status"] == "skipped":
            lines.append("– %s %s: пропущено — %s" % (r["shop"], r["collector"], r["error"]))
        else:
            lines.append("✗ %s %s: ОШИБКА — %s" % (r["shop"], r["collector"], r["error"]))
    return "\n".join(lines) or "нечего собирать"
