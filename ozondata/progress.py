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


def begin(code, collectors, requests=None, shop=None, what=None, run_id=None, workers=1):
    """code — ключ шкалы: магазин или «магазин#запуск» (у магазина может идти несколько сборов сразу).
    collectors — [(имя, название)] по порядку. requests — функция «сколько запросов к Озону уже сделано».
    workers — сколько блоков идёт одновременно (с 1.19.0 сборщики магазина идут параллельно)."""
    shop = shop or _shop_of(code)
    hist = collector_times(shop, [n for n, _ in collectors])
    saved = _saved().get(shop) or {}
    steps = [{"key": n, "title": t, "exp": hist[n][0], "known": hist[n][1], "kind": "collect", "state": "todo"}
             for n, t in collectors]
    with _lock:
        _state[code] = {"steps": steps, "began": time.monotonic(), "last_pct": 0.0, "requests": requests,
                        "saved": saved, "started_at": config.iso(config.now_utc()), "workers": max(1, int(workers)),
                        "shop": shop, "what": what, "run_id": run_id, "waiting": False, "last_sub": None}


def _step(s, key):
    for st in s["steps"]:
        if st["key"] == key:
            return st
    return None


def step_start(code, key):
    """Начат шаг key (сборщик или шаг завершения). Шагов может идти несколько сразу."""
    with _lock:
        s = _state.get(code)
        st = s and _step(s, key)
        if not st:
            return
        st.update(state="run", began=time.monotonic(), sub=None)
        s["waiting"] = False


def step_end(code, key):
    with _lock:
        s = _state.get(code)
        st = s and _step(s, key)
        if not st or st["state"] != "run":
            return
        st["took"] = time.monotonic() - st["began"]
        st["state"], st["sub"] = "done", None
        if st["kind"] == "finish":
            s.setdefault("measured", {})[key] = st["took"]


def sub(code, done=None, total=None, text="", step=None):
    """Ход внутри шага: done из total (дней, окон, страниц) и/или подпись «загружено 12 000 заказов».
    step — какой шаг (когда идут несколько); без него — единственный идущий."""
    with _lock:
        s = _state.get(code)
        if not s:
            return
        run = [st for st in s["steps"] if st["state"] == "run"]
        st = _step(s, step) if step else (run[0] if len(run) == 1 else None)
        if not st or st["state"] != "run":
            return
        frac = None
        if done is not None and total:
            frac = max(0.0, min(1.0, float(done) / float(total)))
        st["sub"] = {"frac": frac, "text": text or "", "at": time.monotonic()}
        s["last_sub"] = st["key"]


def to_finish(code, long_mart=False):
    """Сбор закончен — дальше шаги завершения (витрина и расчёты). Их время — из прошлых сборов."""
    with _lock:
        s = _state.get(code)
        if not s:
            return
        s["steps"] = [st for st in s["steps"] if st["kind"] == "collect"]
        s["waiting"] = True
        for k in finish_keys(long_mart):
            exp = s["saved"].get(k)
            s["steps"].append({"key": k, "title": FINISH_TITLES[k], "exp": float(exp) if exp else DEFAULT_FINISH[k],
                               "known": bool(exp), "kind": "finish", "state": "todo"})


def end(code):
    with _lock:
        s = _state.pop(code, None)
    if s and s.get("measured"):
        _save_finish(s.get("shop") or _shop_of(code), s["measured"])


def _remaining_current(st, now):
    """Идущий шаг: (прошло, осталось, доля). Доля известна — по скорости этого запуска, иначе — по прошлым."""
    el = now - st["began"]
    frac = (st.get("sub") or {}).get("frac")
    if frac is not None and frac >= 0.05 and el >= 3:
        rem = el * (1 - frac) / frac             # по скорости этого запуска
        if frac < 0.2:                           # мало сделано — скорость ещё неточна, смешиваем с прошлыми
            w = frac / 0.2
            rem = w * rem + (1 - w) * max(st["exp"] - el, 0.0)
        return el, max(rem, 0.0), frac
    if el < st["exp"]:
        return el, st["exp"] - el, None
    return el, max(st["exp"] * 0.1, el * 0.25), None   # идёт дольше обычного — остаток не известен


def _short(titles):
    return titles[0] if len(titles) == 1 else "%s и ещё %d" % (titles[0], len(titles) - 1) if titles else ""


def snapshot():
    """Ход всех идущих сборов: {ключ: {shop, what, run_id, pct, step, i, n, detail, elapsed, left, running, …}}.
    Ключ — «магазин#запуск»: у одного магазина может идти несколько сборов сразу.
    Осталось: блоки сбора идут в workers потоков — не меньше самого долгого оставшегося блока и не меньше
    «вся оставшаяся работа / workers»; шаги завершения — друг за другом."""
    now = time.monotonic()
    out = {}
    with _lock:
        for code, s in _state.items():
            steps = s["steps"]
            col = [st for st in steps if st["kind"] == "collect"]
            fin = [st for st in steps if st["kind"] == "finish"]
            run = [st for st in steps if st["state"] == "run"]
            rems, frac, cur_el = [], None, 0.0
            for st in run:
                el, rem, fr = _remaining_current(st, now)
                rems.append((st, rem, fr))
            col_left = [r for st, r, _ in rems if st["kind"] == "collect"] + \
                       [st["exp"] for st in col if st["state"] == "todo"]
            left_c = max(max(col_left, default=0.0), sum(col_left) / s["workers"]) if col_left else 0.0
            left_f = sum(r for st, r, _ in rems if st["kind"] == "finish") + \
                sum(st["exp"] for st in fin if st["state"] == "todo")
            if not fin:          # завершение ещё не началось — его время по прошлым сборам
                left_f = sum(float(s["saved"].get(k) or DEFAULT_FINISH[k]) for k in finish_keys(False))
            left = left_c + left_f
            spent = now - s["began"]
            pct = 100.0 * spent / (spent + left) if spent + left > 0 else 0.0
            pct = max(s["last_pct"], min(99.0, pct))
            s["last_pct"] = pct
            n_collect = len(col)
            done_c = sum(1 for st in col if st["state"] == "done")
            phase = "finish" if any(st["kind"] == "finish" and st["state"] != "todo" for st in steps) else "collect"
            if run:
                title = _short([st["title"] for st in run])
                last = _step(s, s.get("last_sub")) if s.get("last_sub") else None
                pick = last if last in run else run[0]
                sb = pick.get("sub") or {}
                if len(run) == 1:
                    frac = rems[0][2]
                detail = sb.get("text") or ""
                if detail and len(run) > 1:
                    detail = pick["title"] + ": " + detail
            elif s.get("note") and done_c < n_collect and not s.get("waiting"):
                title, detail = s["note"], ""
            elif s.get("waiting"):
                title, detail = "Жду очереди на пересчёт витрины (его делает другой сбор этого магазина)", ""
            elif done_c >= n_collect and n_collect:
                title, detail = "Завершаю", ""
            else:
                title, detail = "Подготовка", ""
            try:
                req = int(s["requests"]()) if s["requests"] else None
            except Exception:
                req = None
            slow = any(fr is None and st["kind"] == "collect" and now - st["began"] > 2 * st["exp"] + 30
                       for st, _, fr in rems)
            out[code] = {
                "pct": round(pct, 1), "step": title, "phase": phase,
                "i": done_c if phase == "collect" else n_collect, "n": n_collect,
                "running": [st["title"] for st in run],
                "detail": detail, "step_pct": round(100 * frac) if frac is not None else None,
                "elapsed": round(spent), "left": round(left),
                "known": all(st["known"] for st in steps if st["state"] != "done") if steps else False,
                "slow": slow, "requests": req, "started_at": s["started_at"],
                "shop": s.get("shop") or _shop_of(code), "what": s.get("what"), "run_id": s.get("run_id"),
            }
    return out


def running(code):
    """Идёт ли сейчас хоть один шаг у этой шкалы."""
    with _lock:
        s = _state.get(code)
        return bool(s and any(st["state"] == "run" for st in s["steps"]))


def note(code, text):
    """Подпись, когда ни один шаг не идёт (например, блок ждёт другой сбор этого магазина)."""
    with _lock:
        s = _state.get(code)
        if s:
            s["note"] = text
