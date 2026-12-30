"""Запуск сборщиков: магазины × сборщики, ошибка одного не останавливает остальные.

В конце — короткий отчёт: что собрано, сколько строк, что упало и почему (таблицы runs, run_methods
и журнал logs/app.log).
"""
import dataclasses
import json
import logging
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import collectors, config, db, progress, shops
from .ozon_card import OzonCardClient
from .clients import PerformanceClient, SellerClient, WbClient
from .http import ApiError, Stopped, stoppable, interruptible_io

log = logging.getLogger("ozondata.runner")

LIVE_EVERY = 300   # с: пока идёт сбор, витрина (графики) пересчитывается за уже загруженное
# Сборы идут параллельно (с 1.17.0): несколько запусков одного магазина — тоже, хоть кнопкой во время идущего
# сбора, хоть по расписанию. Лимиты Озона общие: ограничитель запросов один на ключ (clients._limiter), поэтому
# параллельные запуски вместе не чаще лимита. Один и тот же сборщик магазина одновременно идёт только в одном
# запуске (замок магазин × сборщик): другой запуск сначала делает остальное, потом ждёт; если тот запуск этот
# сборщик уже собрал — не повторяет. Витрина и расчёты после сбора у магазина — по очереди (замок завершения).
_slots = threading.BoundedSemaphore(8)  # общий предел для пересекающихся ручных и плановых сборов
WORKERS = 4             # сколько блоков одного магазина собирается одновременно (1.19.0)
# блок → блоки, которые должны закончиться раньше (если они в этом же сборе): им нужны их таблицы.
# Все, кроме «Товаров», ждут «Товары» (dim_product/dim_sku — список SKU для запросов).
AFTER = {
    "price_details": ["prices"],             # «Цены» дописывают новые товары в dim_product
    "fbo_report": ["postings"], "returns": ["postings"], "stocks_cluster": ["postings"],   # hist_posting_item
    "supply_orders": ["stocks_cluster"],     # остаток на складе назначения — из snap_stock_cluster
}
# блоку хватает, что другой уже начался: отчёт ЛК Озон готовит, пока грузятся заказы, а записывает его блок сам
# после них (ctx.wait)
EARLY = {"fbo_report": {"postings"}}
# блоки одной «полосы» — друг за другом: рекламный API строит отчёты по очереди и выдаёт токен на аккаунт
LANES = {"performance": "performance", "wb_public": "wb", "ozon_public": "ozon"}
PARALLEL_FRESH = 1800   # с: шаг, собранный параллельным запуском не раньше этого, не повторяется
_locks_guard = threading.Lock()
_col_locks = {}                  # (магазин, сборщик) → замок
_fin_locks = {}                  # магазин → замок завершения (rFBS, витрина, события)
_done_ok = {}                    # (магазин, сборщик) → (perf_counter конца, run_id, подпись параметров)
_owed = {}                       # магазин → дни, где данные изменились, а витрина ещё не пересчитана
_active = {}                     # магазин → сколько запусков идёт
_runs = {}                       # run_id → коды магазинов, идущие сейчас запуски
_stops = {}                      # run_id → Event «остановить» (кнопка «Остановить», 1.18.0)
CURRENT = {"run_id": None, "what": None, "shop": None, "collector": None, "started_at": None, "active": {}}
_cur_lock = threading.Lock()
_tl = threading.local()          # какой блок идёт в этом потоке (для ctx.step)


def _owe(code, ctx, today, history):
    """Запомнить изменившиеся дни до удачного пересчёта витрины: сбор могли остановить, а сбор для «Цен» и
    выгрузки витрину не считает. Перезапуск программы их забудет — тогда всё сверит ежедневный сбор."""
    days = set(ctx.extra.get("mart_days") or ())
    first = ctx.extra.get("mart_from")
    if first:
        d, edge = date.fromisoformat(first), today - timedelta(days=history)
        while d < edge:
            days.add(d.isoformat())
            d += timedelta(days=1)
    with _locks_guard:
        _owed.setdefault(code, set()).update(days)


def after_of(c):
    deps = list(AFTER.get(c.name, ()))
    if c.name != "products":
        deps.append("products")
    if c.api == "performance" and c.name != "ads_campaigns":
        deps.append("ads_campaigns")         # остальные блоки рекламы читают список кампаний
    return deps


def lane_of(c):
    return LANES.get(c.api)


def _col_lock(code, name):
    with _locks_guard:
        return _col_locks.setdefault((code, name), threading.Lock())


def _fin_lock(code):
    with _locks_guard:
        return _fin_locks.setdefault(code, threading.Lock())


def busy_shops():
    """Магазины, у которых сейчас идёт сбор."""
    with _locks_guard:
        return sorted(c for c, n in _active.items() if n > 0)


def is_busy(shop_arg="all"):
    """Какие из магазинов запуска сейчас собираются (для подсказки; запуск это не запрещает)."""
    busy = set(busy_shops())
    return [s["code"] for s in shops.resolve(shop_arg) if s["code"] in busy]


def stop(run_id=None, shop=None):
    """Остановить идущие сборы: один запуск, все запуски магазина или все. Уже записанное остаётся.
    После остановки не запускать пересчёты. Текущая транзакция завершится или откатится.
    Возвращает номера запусков, которым отправлена остановка."""
    out = []
    with _cur_lock:
        for rid, codes in list(_runs.items()):
            if (run_id is None or int(run_id) == rid) and (shop is None or shop in codes):
                ev = _stops.get(rid)
                if ev and not ev.is_set():
                    ev.set()
                    out.append(rid)
    if out:
        log.info("Остановка сбора: запуски %s", out)
    return out


def stopping():
    """Запуски, которым нажали «Остановить», которые завершают работу."""
    with _cur_lock:
        return sorted(rid for rid, ev in _stops.items() if ev.is_set())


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
    pkey: str = None           # ключ шкалы этого запуска («M1#12»): у магазина может идти несколько сборов

    ozon_card: object = None
    io: object = None          # сеть в дополнительных потоках блока (util.ahead); None — всё в одном потоке
    wait: object = None        # wait(блок) — дождаться другого блока этого же сбора
    public_cards: dict = field(default_factory=dict)  # только открытые карточки, общие для магазинов запуска

    def step(self, done=None, total=None, text=""):
        """Ход внутри сборщика для шкалы: done из total (дней, окон отчёта) и/или подпись.
        Блоки идут параллельно — шаг шкалы берётся по потоку (какой блок в нём идёт)."""
        db.checkpoint()
        progress.sub(self.pkey or self.code, done, total, text, step=getattr(_tl, "collector", None))


def slot_of(dt_msk, every_hours):
    """Плановый слот, к которому относится момент: 07:40 при шаге 3 ч → 06:00."""
    h = (dt_msk.hour // every_hours) * every_hours
    return dt_msk.replace(hour=h, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")


def _work_for(chosen, schedule=None):
    """Что пересчитать после выбранных источников. Незнакомые блоки обрабатываем полностью."""
    names = {c.name for c in chosen}
    if schedule == "daily" or not names or names & {"products", "postings", "stocks_cluster"}:
        return None
    sources = {
        "mart": {"prices", "price_details", "fbo_report", "returns", "analytics", "local_sale",
                 "ads_campaigns", "ads_cpc_sku", "ads_cpo", "ozon_actions", "pricing_strategy",
                 "seller_rating", "finance", "disposals", "content_rating", "reviews", "questions", "competitors_wb", "competitors_ozon"},
        "cost": {"prices"},
        "events": {"prices", "fbo_report", "ozon_actions", "ads_campaigns", "ads_bids",
                   "ads_cpo", "ads_cpc_sku", "competitors_wb"},
        "supply": {"supply_orders"},
        "alerts": {"ads_campaigns", "ads_today", "ads_bids", "ads_cpc_sku", "ads_cpo"},
    }
    if names - set().union(*sources.values(), {"ad_control"}):
        return None
    work = {target for target, inputs in sources.items() if names & inputs}
    if "events" in work and schedule != "prices":
        work.add("discount")
    return work


def run(shop_arg="all", what="all", trigger="manual", slot=None, schedule=None, opener=None, sleep=time.sleep,
        extra=None):
    """Собрать данные. Возвращает словарь-отчёт. schedule='prices'|'daily'|'refresh' — только сборщики этого расписания."""
    owned = not db.connected()
    codes = sorted({s["code"] for s in shops.resolve(shop_arg)})
    with _locks_guard:
        for c in codes:
            _active[c] = _active.get(c, 0) + 1
    keys = {}
    try:
        return _run(shop_arg, what, trigger, slot, schedule, opener, sleep, extra or {}, keys)
    finally:
        for k in keys.values():
            progress.end(k)           # сбор упал посреди — шкала этого запуска не остаётся висеть
        with _locks_guard:
            for c in codes:
                _active[c] = _active.get(c, 1) - 1
                if _active[c] <= 0:
                    _active.pop(c, None)
        from . import finance_precompute
        finance_precompute.wake.set()
        if owned:
            db.close_all()


def _run(shop_arg, what, trigger, slot, schedule, opener, sleep, extra, keys):
    cfg = config.settings()
    shops.sync_dim()            # код → название для соседних программ (и для старых установок после обновления)
    targets = shops.resolve(shop_arg)
    chosen = collectors.select(what, schedule)
    # «prices» — это и группа: лишние блоки (стратегии, цена покупателя) не нужны ни соседу, ни выгрузке (freshen.py)
    if extra.get("fresh") or extra.get("export"):
        chosen = [c for c in chosen if c.name in str(what).split(",")]
    # свежие данные для соседней программы (fresh.py): она читает заказы, остатки и цены, витрина ей не нужна
    no_mart = extra.get("fresh") or (extra.get("export") and not extra.get("mart"))
    required = set() if no_mart else _work_for(chosen, schedule)
    if extra.pop("more", None) and required:     # сразу за снимком цен идёт полный сбор — журнал посчитает он
        required.discard("events")
    # ежечасный повтор и сбор перед выгрузкой: давно закрытые дни аналитики не перезапрашиваются, в витрине
    # пересчитываются только изменившиеся дни; полностью всё сверяет ежедневный сбор
    short = bool(schedule == "refresh" or extra.get("export"))
    started = config.now_utc()
    now_msk = config.now_msk()
    slot = slot or slot_of(now_msk, cfg["price_every_hours"])
    run_id = db.insert("runs", {"trigger": trigger, "what": what if what else "all",
                                "shops": ",".join(s["code"] for s in targets),
                                "started_at": config.iso(started), "status": "running"})
    ev = threading.Event()
    sleep = stoppable(sleep, ev)        # паузы и запросы клиентов прерываются кнопкой «Остановить»
    with _cur_lock:
        _runs[run_id] = [s["code"] for s in targets]
        _stops[run_id] = ev
        CURRENT.update(run_id=run_id, what=what, started_at=config.iso(started))
    log.info("Запуск %s: магазины %s, сборщики %s", run_id, [s["code"] for s in targets],
             [c.name for c in chosen])
    report = {s["code"]: [] for s in targets}
    mart_from = {}
    ctxs = {}
    public_cards = {}
    # «тот же сбор» — с теми же параметрами; перед выгрузкой блоки собираются так же полно, как обычно
    sig = json.dumps({k: v for k, v in extra.items() if k not in ("export", "mart")}, sort_keys=True, default=str)
    # В Windows monotonic() может дать одну отметку двум последовательным запускам.
    t_start = time.perf_counter()

    owner = threading.current_thread()

    def run_one(shop, base, c, caps, made, names, begun, finished, cond):
        code = shop["code"]
        def wait(name):
            """Дождаться другого блока этого сбора (если он в нём есть)."""
            with cond:
                while name in names and name not in finished:
                    if ev.is_set():
                        raise Stopped()
                    cond.wait(.2)

        def io():
            """Сеть для дополнительного потока этого блока — вызывается в нём самом."""
            _tl.collector = c.name
            return interruptible_io(ev, _tl)
        # у каждого блока свои клиенты (счётчик запросов — его собственный), ограничитель — общий на ключ
        # ежечасный повтор перекачивает те же дни: сырые ответы не копим (их пишет ежедневный сбор), кроме
        # остатков — по ним строится журнал stock_log
        keep = not (schedule == "refresh" or extra.get("export")) or c.name == "stocks_cluster"
        ctx = dataclasses.replace(base,
                                  seller=SellerClient(shop, run_id, opener=opener, sleep=sleep, save_raw=keep),
                                  perf=PerformanceClient(shop, run_id, opener=opener, sleep=sleep, save_raw=keep),
                                  ozon_card=OzonCardClient(opener=opener, sleep=sleep),
                                  wb=WbClient(shop, run_id, opener=opener, sleep=sleep),
                                  io=io, wait=wait)
        made.extend([ctx.seller, ctx.perf, ctx.wb, ctx.ozon_card])
        client = {"performance": ctx.perf, "wb_public": ctx.wb, "ozon_public": ctx.ozon_card}.get(c.api, ctx.seller)
        _tl.collector = c.name
        t0 = time.monotonic()
        row = {"run_id": run_id, "shop": code, "collector": c.name,
               "started_at": config.iso(config.now_utc()), "rows": 0, "error": None}
        done = _done_ok.get((code, c.name))
        if (done and done[1] != run_id and done[2] == sig and (short or not done[3])
                and done[0] > t_start and done[0] >= time.perf_counter() - PARALLEL_FRESH):
            row.update(status="skipped", parallel=True,
                       error="уже собрано параллельным запуском №%s — повторять не нужно" % done[1])
        elif not client.configured:
            row.update(status="skipped", error="ключи не заданы")
        elif c.needs and caps and not caps.get(c.needs):
            row.update(status="skipped", error="нет доступа (%s) — по итогам проверки доступа" % c.needs,
                       no_access=True)
        else:
            try:
                with db.cancellable(ev), db.heavy(_slots), interruptible_io(ev, _tl):
                    with cond:               # место в общем пределе уже занято: ждать этот блок другим можно
                        begun.add(c.name)
                        cond.notify_all()
                    row["rows"] = int(c.run(ctx) or 0)
                row["status"] = "ok"
            except Stopped:
                row.update(status="skipped", stopped=True, error="остановлено кнопкой")
                log.info("%s/%s: остановлено", code, c.name)
            except ApiError as e:
                row.update(status="skipped" if e.no_access else "error", error=str(e)[:1000],
                           no_access=e.no_access)
                log.warning("%s/%s: %s", code, c.name, e)
            except Exception as e:  # сборщик упал — остальные продолжают
                row.update(status="error", error=("%s: %s" % (type(e).__name__, e))[:1000])
                log.error("%s/%s упал:\n%s", code, c.name, traceback.format_exc())
            finally:
                _tl.collector = None
        if row["status"] == "ok":
            _done_ok[(code, c.name)] = (time.perf_counter(), run_id, sig, short)
        row["requests"] = client.counter.n
        row["seconds"] = round(time.monotonic() - t0, 2)
        row["outcome"] = outcome_of(row)
        row.pop("parallel", None)
        row.pop("stopped", None)
        if row["status"] != "ok":
            row["rows"] = None          # сборщик не отработал — это не «0 строк» (например, 0 отзывов)
        db.upsert("run_methods", [row])
        if row["outcome"] not in ("parallel", "stopped"):   # параллельный — наблюдение записал тот запуск
            observe(ctx, c, row)
        with _cur_lock:
            report[code].append(row)

    def collect_shop(shop, ctx, pk, made):
        """Блоки магазина — в WORKERS потоков: блок ждёт только те, без которых ему не на чем работать (after),
        блоки рекламного API — друг за другом (lane), блок, занятый другим запуском этого магазина, — в конце."""
        code = shop["code"]
        caps = shop.get("caps") or {}
        names = {c.name for c in chosen}
        pending, begun, finished, lanes = list(chosen), set(), set(), set()
        cond = threading.Condition()

        def ready(c):
            need, early = set(after_of(c)) & names, EARLY.get(c.name, set())
            return need - early <= finished and need & early <= begun | finished and not (lane_of(c) and lane_of(c) in lanes)

        def worker():
            try:
                work()
            finally:
                if threading.current_thread() is not owner:
                    db.close_all()

        def work():
            while True:
                with cond:
                    while True:
                        if ev.is_set() or not pending:
                            return
                        pick = None
                        for c in pending:
                            if ready(c):
                                lk = _col_lock(code, c.name)
                                if lk.acquire(blocking=False):
                                    pick = (c, lk)
                                    break
                        if pick:
                            break
                        if any(ready(c) for c in pending) and not progress.running(pk):
                            progress.note(pk, "Жду: этот блок сейчас собирает другой сбор магазина")
                        cond.wait(.05)       # ждём конца своего блока, чужого запуска или «Остановить»
                    c, lk = pick
                    pending.remove(c)
                    if lane_of(c):
                        lanes.add(lane_of(c))
                progress.step_start(pk, c.name)
                with _cur_lock:
                    CURRENT["active"].setdefault(pk, [])
                    CURRENT["active"][pk] = CURRENT["active"][pk] + [c.name]
                    CURRENT.update(shop=code, collector=c.name)
                try:
                    run_one(shop, ctx, c, caps, made, names, begun, finished, cond)
                finally:
                    lk.release()
                    progress.step_end(pk, c.name)
                    with _cur_lock:
                        CURRENT["active"][pk] = [x for x in CURRENT["active"].get(pk, []) if x != c.name]
                    with cond:
                        finished.add(c.name)
                        lanes.discard(lane_of(c))
                        cond.notify_all()

        n = max(1, min(WORKERS, len(chosen)))
        if n == 1:
            worker()
        else:
            ts = [threading.Thread(target=worker, daemon=True, name="collect-%s-%d" % (code, i)) for i in range(n)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()

    def finish_shop(code, pk):
        from . import mart
        from . import rfbs
        long_mart = _long_mart(mart_from.get(code), cfg)
        with db.heavy(_fin_lock(code)):       # два запуска одного магазина считают витрину и события по очереди
            db.checkpoint()
            progress.step_start(pk, "rfbs")
            try:      # rFBS не учитываем: отметить товары «только rFBS» и убрать уже собранное по ним
                if required is None:
                    rfbs.refresh(code)
                    rfbs.purge(code)
                else:
                    rfbs.purge(code, tables={t for c in chosen for t in c.tables})
            except Exception:
                db.checkpoint()
                log.error("%s: не удалось убрать данные rFBS:\n%s", code, traceback.format_exc())
            db.checkpoint()
            progress.step_end(pk, "rfbs")
            mk = "mart_long" if long_mart else "mart"
            progress.step_start(pk, mk)
            try:
                if required is None or "mart" in required:
                    with _locks_guard:
                        days = set(_owed.get(code) or ())
                    mart.rebuild(code, mart_from.get(code), None, days)
                    with _locks_guard:
                        _owed.get(code, set()).difference_update(days)
            except Exception:
                db.checkpoint()
                log.error("Витрина %s не пересчиталась:\n%s", code, traceback.format_exc())
            db.checkpoint()
            progress.step_end(pk, mk)
            progress.step_start(pk, "derived")
            if required is None:
                derived(code)
            elif required - {"mart"}:
                derived(code, work=required)
            progress.step_end(pk, "derived")

    def one_shop(shop):
        try:
            collect_and_finish(shop)
        except Stopped:
            pass
        finally:
            if threading.current_thread() is not owner:
                db.close_all()

    def collect_and_finish(shop):
        code = shop["code"]
        pk = keys[code] = "%s#%s" % (code, run_id)
        ctx = Ctx(shop, code, run_id, None, None, slot, config.iso(config.now_utc()),
                  now_msk.strftime("%Y-%m-%d"), cfg, dict(extra, short=short), public_cards=public_cards)
        if required is None or "supply" in required:
            ctx.extra["derive"] = True
        ctx.pkey = pk
        ctxs[code] = ctx
        made = []
        progress.begin(pk, [(c.name, c.title) for c in chosen],
                       requests=lambda: sum(x.counter.n for x in list(made)),
                       shop=code, what=what, run_id=run_id, workers=min(WORKERS, max(1, len(chosen))))
        try:
            collect_shop(shop, ctx, pk, made)
        finally:
            with _cur_lock:
                CURRENT["active"].pop(pk, None)
            _owe(code, ctx, now_msk.date(), int(cfg["history_days"]))
            # сборщик может попросить пересчитать витрину с более ранней даты (первая загрузка заказов за год)
            mart_from[code] = ctx.extra.get("mart_from") or extra.get("date_from")
            if ctx.extra.get("mart_from") and not extra.get("date_from"):
                # блоки просят только раньше обычного окна; само окно (history_days) считается всегда
                mart_from[code] = min(mart_from[code], (now_msk.date() - timedelta(days=int(cfg["history_days"]))).isoformat())
            if not ev.is_set():
                if not mart_from[code] and chosen and (extra.get("fresh") or
                                                       all(c.schedule == "prices" for c in chosen)):
                    mart_from[code] = (now_msk.date() - timedelta(days=1)).isoformat()
                progress.to_finish(pk, long_mart=_long_mart(mart_from[code], cfg))
        # витрина и расчёты магазина — сразу после его сбора, не дожидаясь других магазинов
        try:
            with db.cancellable(ev):
                finish_shop(code, pk)
        finally:
            progress.end(pk)

    # пока идёт долгий сбор (догрузка года), графики заполняются по ходу: раз в LIVE_EVERY с
    # витрина пересчитывается за уже загруженные дни; в конце — как обычно, полностью
    stop = threading.Event()

    def live():
        try:
            with db.cancellable(ev):
                refresh_live()
        except Stopped:
            pass
        finally:
            db.close_all()

    def refresh_live():
        from . import mart
        cursors = {}
        while not stop.wait(LIVE_EVERY):
            for code, ctx in list(ctxs.items()):
                if stop.is_set() or ev.is_set():
                    return
                earliest = ctx.extra.get("mart_from") or extra.get("date_from")
                if not _long_mart(earliest, cfg):
                    continue
                fl = _fin_lock(code)
                if not fl.acquire(blocking=False):      # витрину этого магазина сейчас считает другой запуск
                    continue
                try:
                    t0 = time.monotonic()
                    # Во время годовой догрузки обновляем только свежие дни.
                    # При долгой догрузке продвигаемся по две недели за проход.
                    # Полный диапазон пересчитывается в конце сбора.
                    first = date.fromisoformat(str(earliest)[:10])
                    origin, start = cursors.get(code, (first, first))
                    if first < origin or start > now_msk.date():
                        origin = start = first
                    end = min(start + timedelta(days=13), now_msk.date())
                    mart.rebuild(code, start.isoformat(), end.isoformat())
                    cursors[code] = (origin, end + timedelta(days=1))
                    log.info("%s: витрина пересчитана по ходу сбора (%.0f с)", code, time.monotonic() - t0)
                except Exception:
                    db.checkpoint()
                    log.warning("%s: витрина по ходу сбора не пересчиталась:\n%s", code, traceback.format_exc())
                finally:
                    fl.release()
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
    # порядок строк отчёта — как у блоков, не как они закончили
    order = {c.name: i for i, c in enumerate(chosen)}
    report = [r for s in targets for r in sorted(report[s["code"]], key=lambda r: order.get(r["collector"], 0))]
    errors = [r for r in report if r["status"] == "error"]
    oks = [r for r in report if r["status"] == "ok"]
    status = "ok" if not errors else ("partial" if oks else "error")
    if ev.is_set():
        status = "stopped"
        done_names = {(r["shop"], r["collector"]) for r in report}
        left = [c.title for c in chosen for s_ in targets if (s_["code"], c.name) not in done_names]
    summary = summarize(report)
    if status == "stopped":
        summary += "\n■ Сбор остановлен кнопкой" + (": не собиралось — %s" % ", ".join(dict.fromkeys(left))
                                                     if left else "")
    db.update("runs", {"run_id": run_id}, {"finished_at": config.iso(config.now_utc()), "status": status,
                                           "summary": summary})
    with _cur_lock:
        _runs.pop(run_id, None)
        _stops.pop(run_id, None)
        for s in targets:
            CURRENT["active"].pop(keys.get(s["code"]), None)
        if not _runs:                 # другой запуск ещё идёт — его состояние не трогаем
            CURRENT.update(run_id=None, shop=None, collector=None, what=None, started_at=None, active={})
        elif CURRENT.get("run_id") == run_id:
            last = max(_runs)
            CURRENT.update(run_id=last)
    log.info("Запуск %s закончен (%s):\n%s", run_id, status, summary)
    return {"run_id": run_id, "status": status, "slot": slot, "items": report, "summary": summary}


def outcome_of(row):
    """Итог сборщика: data / empty / no_access / not_configured / parallel / stopped / error (см. run_methods.outcome)."""
    if row["status"] == "ok":
        return "data" if row.get("rows") else "empty"
    if row.get("parallel"):
        return "parallel"
    if row.get("stopped"):
        return "stopped"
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


def derived(code, work=None):
    if work is None:
        work = {"cost", "events", "discount", "supply", "alerts"}
    with db.heavy():
        _derived(code, work)


def _derived(code, work):
    """Журнал событий, скидка Озона, поставки (остаток после приёмки), уведомления о рекламе — по уже собранному (после витрины: ДРР в событиях рекламы берётся из неё)."""
    from . import adalert, discount, events, finance, supply
    try:      # себестоимость из ЛК (net_price в снимке цен) поменялась — пересчитать прибыль за все дни
        db.checkpoint()
        if "cost" in work and finance.sync_cabinet_costs(code):
            finance.rebuild_mart(code)
    except Exception:
        db.checkpoint()
        log.error("%s: себестоимость из ЛК не обновилась:\n%s", code, traceback.format_exc())
    for key, name, fn in (("events", "журнал событий", events.rebuild),
                          ("discount", "скидка Озона", discount.rebuild),
                          ("supply", "поставки: приёмка и остаток", supply.rebuild),
                          ("alerts", "реклама: резкий рост расхода", adalert.rebuild)):
        db.checkpoint()
        if key not in work:
            continue
        try:
            fn(code)
        except Exception:
            db.checkpoint()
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
