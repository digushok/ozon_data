"""Встроенное расписание (программа работает на сервере круглосуточно, cron не нужен).

- Цены и индекс цен: каждый час по Москве (шаг — в настройках).
  Если сервер включился в 07:40, слот 07:00 снимается сразу (с фактическим временем снимка),
  а более ранние слоты, которые проспали, записываются как missed — их не догоняем,
  потому что цену «на 03:00» задним числом узнать нельзя.
- Ежедневный сбор: раз в день в заданное время (по умолчанию 06:30). Если в это время
  программа была выключена — запустится, как только включится, в тот же день.
  Пропущенные дни отмечаются missed; история (заказы, финансы) всё равно догрузится,
  потому что каждый день перекачиваются последние N дней.
- Ежечасный повтор (refresh): то же, что в ежедневном сборе (кроме цен конкурентов), чтобы при открытии
  всё было свежим. Начинается после первого ежедневного сбора; пропущенные часы не догоняются и не отмечаются.

Долгие сборы (ежедневный и повтор) идут в отдельном потоке, снимки цен их не ждут. Магазины — одновременно: ключи и
лимиты Озона у них свои. Новый долгий сбор начинается, когда закончились все прошлые.
"""
import logging
import threading
import time
from datetime import datetime, timedelta

from . import config, db, runner, shops

log = logging.getLogger("ozondata.scheduler")

STATE = {"running": False, "last_tick": None, "next": {}}
_heavy = []          # потоки долгих сборов (по одному на магазин)


def _parse_slot(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M").replace(tzinfo=config.MSK)


def _fmt(dt):
    return dt.strftime("%Y-%m-%dT%H:%M")


def price_slots_between(last_slot, due_slot, every):
    """Слоты строго между last_slot и due_slot — это пропуски."""
    out = []
    if not last_slot:
        return out
    t = _parse_slot(last_slot) + timedelta(hours=1)
    end = _parse_slot(due_slot)
    while t < end:
        if t.hour % every == 0:
            out.append(_fmt(t))
        t += timedelta(hours=1)
    return out


def daily_slot(now_msk, daily_at):
    hh, mm = map(int, daily_at.split(":"))
    return now_msk.replace(hour=hh, minute=mm, second=0, microsecond=0)


def _last_slot(shop, kind):
    r = db.rows("SELECT MAX(slot) AS s FROM snapshot_slots WHERE shop=? AND kind=?", (shop, kind))
    return r[0]["s"] if r else None


def _has(shop, kind, slot):
    return bool(db.rows("SELECT 1 FROM snapshot_slots WHERE shop=? AND kind=? AND slot=?", (shop, kind, slot)))


def _mark(shop, kind, slot, status, run_id=None):
    db.upsert("snapshot_slots", [{"shop": shop, "kind": kind, "slot": slot, "status": status, "run_id": run_id,
                                  "done_at": config.iso(config.now_utc())}])


def _close(shop, kind, slot, res):
    st = {"ok": "ok", "partial": "partial", "stopped": "stopped"}.get(res["status"], "failed")
    _mark(shop, kind, slot, st, res["run_id"])


def _heavy_busy():
    return any(t.is_alive() for t in _heavy)


def _background(jobs):
    """Каждый долгий сбор — в своём потоке. Расчёты после сбора всё равно идут по одному (db.heavy)."""
    def work(job):
        try:
            job()
        except Exception:
            log.exception("Ошибка расписания")
        finally:
            db.close_all()
    _heavy[:] = [threading.Thread(target=work, args=(j,), daemon=True, name="scheduler-heavy") for j in jobs]
    for t in _heavy:
        t.start()


def tick(now_msk=None, run=runner.run, spawn=None):
    """Один шаг расписания. Возвращает список действий (для тестов и журнала). Долгие сборы выполняет
    spawn (в программе — фоновый поток), без него — сразу, по порядку."""
    cfg = config.settings()
    now_msk = now_msk or config.now_msk()
    STATE["last_tick"] = config.iso(config.now_utc())
    done = []
    every = int(cfg["price_every_hours"])
    due_price = runner.slot_of(now_msk, every)
    d_slot_dt = daily_slot(now_msk, cfg["daily_at"])
    every_r = int(cfg["refresh_every_hours"])
    due_refresh = every_r and runner.slot_of(now_msk, every_r)
    STATE["next"] = {
        "prices": _fmt(_parse_slot(due_price) + timedelta(hours=every)),
        "daily": _fmt(d_slot_dt if now_msk < d_slot_dt else d_slot_dt + timedelta(days=1)),
        "refresh": _fmt(_parse_slot(due_refresh) + timedelta(hours=every_r)) if every_r else None,
    }
    heavy = []
    if cfg.get("paused"):
        return done
    for shop in shops.all_shops(enabled_only=True):
        code = shop["code"]
        if not shop.get("api_key"):
            continue
        # --- цены ---
        if not _has(code, "prices", due_price):
            for miss in price_slots_between(_last_slot(code, "prices"), due_price, every):
                if not _has(code, "prices", miss):
                    _mark(code, "prices", miss, "missed")
                    done.append(("missed", code, "prices", miss))
            # сразу за снимком идёт полный сбор — журнал событий посчитает он, второй раз не нужно
            more = not _heavy_busy() and _heavy_due(code, now_msk, d_slot_dt, due_refresh)
            res = run(code, "all", trigger="schedule", slot=due_price, schedule="prices",
                      **({"extra": {"more": True}} if more else {}))
            _close(code, "prices", due_price, res)
            done.append(("run", code, "prices", due_price))
        # --- раз в день и ежечасный повтор ---
        if not _heavy_busy():
            heavy.extend(_due_heavy(code, now_msk, d_slot_dt, due_price, due_refresh, done))
    if heavy:
        def one(code, kind, slot, price_slot, also):
            res = run(code, "all", trigger="schedule", slot=price_slot, schedule=kind)
            _close(code, kind, slot, res)
            if also:                        # ежедневный сбор заменяет повтор этого часа
                _close(code, "refresh", also, res)
        if spawn:
            spawn([lambda x=x: one(*x) for x in heavy])
        else:
            for x in heavy:
                one(*x)
    return done


def _heavy_due(code, now_msk, d_slot_dt, due_refresh):
    """Пора ли магазину собираться долгим сбором (без отметок о пропусках)."""
    if now_msk >= d_slot_dt and not _has(code, "daily", _fmt(d_slot_dt)):
        return True
    return bool(due_refresh and _last_slot(code, "daily") and not _has(code, "refresh", due_refresh))


def _due_heavy(code, now_msk, d_slot_dt, due_price, due_refresh, done):
    """Что пора собрать долгим сбором: [(магазин, вид, слот, слот цен, слот повтора, который он заменяет)]."""
    last = _last_slot(code, "daily")
    today = _fmt(d_slot_dt)
    if now_msk >= d_slot_dt and not _has(code, "daily", today):
        if last:
            t = _parse_slot(last) + timedelta(days=1)
            while _fmt(t) < today:
                if not _has(code, "daily", _fmt(t)):
                    _mark(code, "daily", _fmt(t), "missed")
                    done.append(("missed", code, "daily", _fmt(t)))
                t += timedelta(days=1)
        done.append(("run", code, "daily", today))
        return [(code, "daily", today, due_price, due_refresh or None)]
    # повтор — только после первого ежедневного: первую загрузку (год истории) делает он
    if due_refresh and last and not _has(code, "refresh", due_refresh):
        done.append(("run", code, "refresh", due_refresh))
        return [(code, "refresh", due_refresh, due_price, None)]
    return []


def _loop(stop):
    log.info("Расписание запущено")
    while not stop.is_set():
        try:
            for act in tick(spawn=_background):
                log.info("Расписание: %s", act)
        except Exception:
            log.exception("Ошибка расписания")
        stop.wait(30)


_stop = threading.Event()


def start():
    if STATE["running"]:
        return
    STATE["running"] = True
    threading.Thread(target=_loop, args=(_stop,), daemon=True, name="scheduler").start()


def stop():
    _stop.set()
