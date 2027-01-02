"""Готовые расчёты вкладок: сервер считает их сам, а страница получает без ожидания.

Что считать, берётся из самой страницы: каждый расчётный запрос запоминается (DATA_DIR/precalc.json,
даты — относительно сегодня). Когда в базе появились новые данные и сбор закончился, а также после
полуночи по Москве всё запомненное считается заново. Сами ответы лежат в памяти.

Пока идёт пересчёт или сбор, отдаётся прошлый ответ. Если пользователь что-то сохранил — все ответы
выбрасываются сразу, чтобы изменение было видно тут же.
"""
import json
import logging
import os
import re
import threading
import time
from datetime import date, timedelta

from . import config, db, fresh, runner

log = logging.getLogger("ozondata.precalc")

# расчётные запросы страницы, в порядке пересчёта: сначала «Аналитика», потом «Финансы»
PATHS = ["/api/analytics/meta", "/api/analytics/overview", "/api/analytics", "/api/finance", "/api/finance/costs",
         "/api/yesterday", "/api/events", "/api/discount", "/api/groups", "/api/tables"]
# после этих запросов готовые ответы не годятся
CHANGES = {"/api/shop/save", "/api/shop/delete", "/api/settings", "/api/groups/mode", "/api/group/set",
           "/api/group/rename", "/api/competitor/save", "/api/competitor/active", "/api/competitor/note",
           "/api/competitor/delete", "/api/event/save", "/api/event/delete", "/api/discount/launch",
           "/api/derived/rebuild", "/api/finance/costs/save", "/api/finance/supplies/save", "/api/shop/tax"}
KEEP_DAYS = 7          # запрос, который столько дней не спрашивали, больше не пересчитывается
LIMIT = 60             # сколько разных запросов помним
QUIET = 15             # секунд без записей в базу, прежде чем пересчитывать
PATIENCE = {"/api/finance": 8}   # столько секунд запрос страницы ждёт расчёта, дальше — «подождите», расчёт идёт в фоне
LAZY = 1800            # после короткого сбора для «Цен» (fresh.py) — не сразу, а раз в полчаса: витрина не менялась
ISO = re.compile(r"\d{4}-\d{2}-\d{2}$")


def _today():
    return config.now_msk().date()


def _relative(body):
    """Даты периода → «дней от сегодня»: завтра тот же запрос страницы будет с другими датами."""
    today = _today()
    return {k: {"days": (date.fromisoformat(v) - today).days}
            if k in ("from", "to") and isinstance(v, str) and ISO.match(v) else v for k, v in body.items()}


def _absolute(body):
    today = _today()
    return {k: (today + timedelta(days=v["days"])).isoformat()
            if k in ("from", "to") and isinstance(v, dict) else v for k, v in body.items()}


def _dump(v):
    return json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)


class Precalc:
    def __init__(self):
        self._lock = threading.Lock()
        self.active = False      # без фонового пересчёта (тесты) готовые ответы не отдаются
        self.results = {}        # (сегодня, путь, тело) → ответ в JSON
        self.requests = {}       # путь + тело с относительными датами → {path, body, used}
        self.epoch = 0           # растёт при сохранениях пользователя
        self.generation = 0      # растёт, когда страница должна перечитать данные
        self._jobs = {}          # долгие расчёты в фоне: (epoch, сегодня, путь, тело) → {ready, data, error}

    # ---------------- список запросов ----------------
    def _path(self):
        return os.path.join(config.DATA_DIR, "precalc.json")

    def load(self):
        with self._lock:
            self.requests = {r["path"] + _dump(r["body"]): r for r in config.read_json(self._path(), [])
                             if r.get("path") in PATHS}

    def _remember(self, path, body):
        if body.get("q"):          # поиск по событиям — разовый
            return
        rel = _relative(body)
        key, today = path + _dump(rel), _today().isoformat()
        old = self.requests.get(key)
        if old and old["used"] == today:
            return
        self.requests[key] = {"path": path, "body": rel, "used": today}
        since = (_today() - timedelta(days=KEEP_DAYS)).isoformat()
        alive = sorted((kv for kv in self.requests.items() if kv[1]["used"] >= since),
                       key=lambda kv: kv[1]["used"], reverse=True)[:LIMIT]
        self.requests = dict(alive)
        try:
            config.write_json(self._path(), list(self.requests.values()))
        except OSError:
            log.warning("Список расчётов не записан", exc_info=True)

    # ---------------- ответы ----------------
    def invalidate(self):
        with self._lock:
            self.epoch += 1
            self.generation += 1
            self.results.clear()

    def _compute(self, path, body, fn):
        """Посчитать и запомнить. Ответ «подождите» и ответ, посчитанный до чьего-то сохранения, не храним."""
        epoch, today = self.epoch, _today().isoformat()
        value = fn(body)
        data = _dump(value).encode("utf-8")
        with self._lock:
            if epoch == self.epoch and not value.get("waiting") and not value.get("updating"):
                self.results[(today, path, _dump(body))] = data
        return data

    def serve(self, path, body, fn):
        if not self.active or path not in PATHS:
            return fn(body)
        with self._lock:
            self._remember(path, body)
            data = self.results.get((_today().isoformat(), path, _dump(body)))
        if data is not None:
            return data
        if path in PATIENCE:
            return self._patient(path, body, fn, PATIENCE[path])
        return self._compute(path, body, fn)

    def _patient(self, path, body, fn, limit):
        """Не держать запрос минутами: телефон обрывает связь и вместо отчёта видна ошибка. Повторный такой же
        запрос ждёт тот же расчёт, а не начинает новый."""
        with self._lock:
            key = (self.epoch, _today().isoformat(), path, _dump(body))
            job = self._jobs.get(key)
            if job is None:
                job = self._jobs[key] = {"ready": threading.Event(), "data": None, "error": None}

                def work():
                    try:
                        job["data"] = self._compute(path, body, fn)
                    except Exception as e:
                        job["error"] = e
                    finally:
                        with self._lock:
                            self._jobs.pop(key, None)
                        job["ready"].set()
                        db.close_all()
                threading.Thread(target=work, daemon=True, name="calc").start()
        if not job["ready"].wait(limit):
            return {"waiting": "Считаем отчёт…"}
        if job["error"] is not None:
            raise job["error"]
        return job["data"]

    # ---------------- пересчёт ----------------
    def refresh(self, routes):
        """Посчитать всё запомненное. False — начался сбор, досчитаем после него."""
        t0 = time.monotonic()
        with self._lock:
            todo = sorted(self.requests.values(), key=lambda r: PATHS.index(r["path"]))
        fresh = set()
        for r in todo:
            if runner.busy_shops():
                return False
            body = _absolute(r["body"])
            try:
                self._compute(r["path"], body, routes[r["path"]])
            except (ValueError, KeyError) as e:           # магазина или группы больше нет
                log.info("Расчёт %s пропущен: %s", r["path"], e)
            except Exception:
                log.exception("Расчёт %s не получился", r["path"])
            fresh.add((_today().isoformat(), r["path"], _dump(body)))
        with self._lock:
            # остальное посчитано по старым данным
            self.results = {k: v for k, v in self.results.items() if k in fresh}
            self.generation += 1
        if todo:
            log.info("Вкладки посчитаны заранее: %d расчётов за %.1f с", len(todo), time.monotonic() - t0)
        return True

    def run(self, stop, routes, version, pause=5):
        """Следит за базой: появились новые данные или наступил новый день — пересчитать."""
        self.load()
        self.active = True
        seen, due, pending, polled = None, 0.0, False, 0.0
        while not stop.is_set():
            try:
                now = (version(), _today(), self.epoch)   # база, день, сохранения пользователя
                clock = time.monotonic()
                if now != seen:
                    if seen and now[1:] == seen[1:] and fresh.last_active() >= polled:
                        if not pending:                   # писал только сбор для «Цен» (или вместе с ним)
                            due, pending = clock + LAZY, True
                    else:
                        # при запуске программы считаем сразу
                        due, pending = 0.0 if seen is None else clock + QUIET, True
                    seen = now
                polled = clock
                if pending and not runner.busy_shops() and time.monotonic() >= due:
                    pending = not self.refresh(routes)
            except Exception:
                log.exception("Расчёт заранее: ошибка")
            finally:
                db.close_all()
            stop.wait(pause)
