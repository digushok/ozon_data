"""Ход сбора для шкалы в интерфейсе: по каждому магазину — шаги, текущий шаг, проценты и «осталось ~».

Шаг сбора — сборщик (заказы, цены, остатки…), затем завершение: rFBS, витрина, события, скидка, поставки.
Сколько идёт каждый шаг — по прошлым сборам этого магазина: у сборщиков — медиана секунд из run_methods
(последние удачные запуски), у шагов завершения — свой файл progress_times.json в папке данных.
Так шкала честная на настоящих данных: долгие шаги (заказы за год, отчёт ЛК) занимают на ней столько места,
сколько они обычно идут.

Внутри долгого шага сборщик сообщает, сколько уже сделано (ctx.step: дни, окна отчёта, страницы).
Когда доля известна, остаток шага считается по скорости этого запуска: первая загрузка года, которая идёт
в десятки раз дольше обычного ежедневного сбора, не стоит на 99%. Без доли — по прошлым запускам.

Проценты = прошло / (прошло + осталось), назад не идут, до конца сбора не больше 99.
"""
import json
import os
import statistics
import threading
import time

from . import config, db

DEFAULT_COLLECTOR = 8.0     # сборщик без истории (первый сбор) — секунд
DEFAULT_FINISH = {"rfbs": 1.0, "mart": 20.0, "mart_long": 120.0, "derived": 10.0}
TIMES_FILE = "progress_times.json"

_lock = threading.Lock()
_state = {}                 # код магазина → состояние


def _times_path():
    return os.path.join(config.DATA_DIR, TIMES_FILE)


def _saved():
    try:
        with open(_times_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_finish(code, measured):
    d = _saved()
    shop = d.get(code) if isinstance(d.get(code), dict) else {}
    shop.update({k: round(v, 2) for k, v in measured.items()})
    d[code] = shop
    tmp = _times_path() + ".tmp"
    try:
        os.makedirs(config.DATA_DIR, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, _times_path())
    except OSError:
        pass


def collector_times(code, names, last=5):
    """Сколько секунд обычно идёт каждый сборщик у магазина: медиана последних удачных запусков."""
    out = {}
    for n in names:
        try:
            rows = db.rows("""SELECT seconds FROM run_methods WHERE shop=? AND collector=? AND status='ok'
                              AND seconds IS NOT NULL ORDER BY run_id DESC LIMIT ?""", (code, n, last))
        except Exception:
            rows = []
        vals = [float(r["seconds"]) for r in rows if r["seconds"] is not None]
        out[n] = (statistics.median(vals), True) if vals else (DEFAULT_COLLECTOR, False)
    return out


def finish_keys(long_mart):
    return ["rfbs", "mart_long" if long_mart else "mart", "derived"]


FINISH_TITLES = {"rfbs": "Убираю rFBS", "mart": "Пересчёт витрины", "mart_long": "Пересчёт витрины за весь период",
                 "derived": "События, скидка Озона, поставки"}


def _shop_of(key):
    return str(key).split("#", 1)[0]


def begin(code, collectors, requests=None, shop=None, what=None, run_id=None):
    """code — ключ шкалы: магазин или «магазин#запуск» (у магазина может идти несколько сборов сразу).
    collectors — [(имя, название)] по порядку. requests — функция «сколько запросов к Озону уже сделано»."""
    shop = shop or _shop_of(code)
    hist = collector_times(shop, [n for n, _ in collectors])
    saved = _saved().get(shop) or {}
    steps = [{"key": n, "title": t, "exp": hist[n][0], "known": hist[n][1], "kind": "collect"} for n, t in collectors]
    with _lock:
        _state[code] = {"steps": steps, "i": -1, "began": time.monotonic(), "step_began": time.monotonic(),
                        "done_s": 0.0, "sub": None, "last_pct": 0.0, "requests": requests, "saved": saved,
                        "finish": None, "started_at": config.iso(config.now_utc()),
                        "shop": shop, "what": what, "run_id": run_id}


def step_start(code, key):
    """Начат шаг key (сборщик или шаг завершения)."""
    with _lock:
        s = _state.get(code)
        if not s:
            return
        now = time.monotonic()
        for i, st in enumerate(s["steps"]):
            if st["key"] == key:
                s["i"], s["step_began"], s["sub"], s["waiting"] = i, now, None, False
                return


def step_end(code, key):
    with _lock:
        s = _state.get(code)
        if not s or s["i"] < 0 or s["steps"][s["i"]]["key"] != key:
            return
        st = s["steps"][s["i"]]
        st["took"] = time.monotonic() - s["step_began"]
        s["done_s"] += st["took"]
        if st["kind"] == "finish":
            s.setdefault("measured", {})[key] = st["took"]
        s["i"] += 1
        s["step_began"], s["sub"] = time.monotonic(), None


def sub(code, done=None, total=None, text=""):
    """Ход внутри шага: done из total (дней, окон, страниц) и/или подпись «загружено 12 000 заказов»."""
    with _lock:
        s = _state.get(code)
        if s:
            frac = None
            if done is not None and total:
                frac = max(0.0, min(1.0, float(done) / float(total)))
            s["sub"] = {"frac": frac, "text": text or "", "at": time.monotonic()}


def to_finish(code, long_mart=False):
    """Сбор закончен — дальше шаги завершения (витрина и расчёты). Их время — из прошлых сборов."""
    with _lock:
        s = _state.get(code)
        if not s:
            return
        s["steps"] = [st for st in s["steps"] if st["kind"] == "collect"]
        s["i"], s["sub"], s["waiting"] = len(s["steps"]), None, True
        for k in finish_keys(long_mart):
            exp = s["saved"].get(k)
            s["steps"].append({"key": k, "title": FINISH_TITLES[k], "exp": float(exp) if exp else DEFAULT_FINISH[k],
                               "known": bool(exp), "kind": "finish"})


def end(code):
    with _lock:
        s = _state.pop(code, None)
    if s and s.get("measured"):
        _save_finish(s.get("shop") or _shop_of(code), s["measured"])


def _remaining_current(s, now):
    st = s["steps"][s["i"]]
    el = now - s["step_began"]
    frac = (s["sub"] or {}).get("frac")
    if frac is not None and frac >= 0.05 and el >= 3:
        rem = el * (1 - frac) / frac             # по скорости этого запуска
        if frac < 0.2:                           # мало сделано — скорость ещё неточна, смешиваем с прошлыми
            w = frac / 0.2
            rem = w * rem + (1 - w) * max(st["exp"] - el, 0.0)
        return el, max(rem, 0.0), frac
    if el < st["exp"]:
        return el, st["exp"] - el, None
    return el, max(st["exp"] * 0.1, el * 0.25), None   # идёт дольше обычного — остаток не известен


def snapshot():
    """Ход всех идущих сборов: {ключ: {shop, what, run_id, pct, step, i, n, detail, elapsed, left, …}}.
    Ключ — «магазин#запуск»: у одного магазина может идти несколько сборов сразу."""
    now = time.monotonic()
    out = {}
    with _lock:
        for code, s in _state.items():
            steps, i = s["steps"], s["i"]
            if s.get("waiting"):      # свой сбор закончен, другие магазины ещё собираются
                cur_el, cur_rem, frac, title = 0.0, 0.0, None, "Жду, пока соберутся другие магазины"
            elif i < 0 or i >= len(steps):
                cur_el, cur_rem, frac, title = 0.0, 0.0, None, "Подготовка"
                if i >= len(steps) and steps:
                    title = "Завершаю"
            else:
                cur_el, cur_rem, frac = _remaining_current(s, now)
                title = steps[i]["title"]
            rest = sum(st["exp"] for st in steps[(i if s.get("waiting") else i + 1) if i >= 0 else 0:]) if i < len(steps) else 0.0
            spent = s["done_s"] + cur_el
            left = cur_rem + rest
            pct = 100.0 * spent / (spent + left) if spent + left > 0 else 0.0
            pct = max(s["last_pct"], min(99.0, pct))
            s["last_pct"] = pct
            sb = s["sub"] or {}
            n_collect = sum(1 for st in steps if st["kind"] == "collect")
            phase = "finish" if 0 <= i < len(steps) and steps[i]["kind"] == "finish" else "collect"
            try:
                req = int(s["requests"]()) if s["requests"] else None
            except Exception:
                req = None
            out[code] = {
                "pct": round(pct, 1), "step": title, "phase": phase,
                "i": n_collect if phase == "finish" or i >= len(steps) else min(i + 1, n_collect) if i >= 0 else 0,
                "n": n_collect,
                "detail": sb.get("text") or "", "step_pct": round(100 * frac) if frac is not None else None,
                "elapsed": round(now - s["began"]), "left": round(left),
                "known": all(st["known"] for st in steps[max(i, 0):]) if steps else False,
                "slow": frac is None and 0 <= i < len(steps) and cur_el > 2 * steps[i]["exp"] + 30,
                "requests": req, "started_at": s["started_at"],
                "shop": s.get("shop") or _shop_of(code), "what": s.get("what"), "run_id": s.get("run_id"),
            }
    return out
