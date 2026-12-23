"""Свежие данные по просьбе соседней программы («Поставки», вкладка «Цены»): заказы, остатки и цены одного магазина.

Соседу не нужны свои запросы к Озону: он просит /api/fresh, ждёт ready в /api/fresh/status и читает ту же базу.
Собираются только устаревшие блоки; остатки — только названных товаров (skus). Просьба с другими товарами во время
сбора не теряется: остатки по ним собираются следом. Витрина после такого сбора не пересчитывается — её обновляют
снимки цен (каждые 3 часа) и ежедневный сбор.

report=1 — ещё и короткий отчёт ЛК «Оплачено покупателем» (REPORT_DAYS дней): Озон готовит его не сразу, поэтому он
идёт после основных блоков, отдельно, и ready его не ждёт — см. status()["report"].
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from . import config, db, progress, runner, shops

log = logging.getLogger("ozondata.fresh")

NAMES = ("postings", "stocks_cluster", "prices")
REPORT = "fbo_report"
MAX_AGE_MIN = 10          # данные не старше — повторно не собираем
REPORT_AGE_MIN = 30       # отчёт с оплатой покупателя — реже: Озон строит его отдельно
REPORT_DAYS = 2
_lock = threading.Lock()
_jobs = {}                # магазин → {names, skus, pending, report, running, after, errors} — основные блоки
_reports = {}             # магазин → {running, tried, error} — отчёт с оплатой покупателя
_ended = [float("-inf")]  # когда закончился последний такой сбор (monotonic)


def last_active():
    """Когда последний раз шёл сбор по просьбе соседа (monotonic); идёт сейчас — текущее время."""
    with _lock:
        busy = any(j["running"] for j in _jobs.values()) or any(r["running"] for r in _reports.values())
        return time.monotonic() if busy else _ended[0]


def _shop(b):
    """Магазин по коду или по Client-Id (у соседних программ свои названия магазинов)."""
    for s in shops.all_shops():
        if (b.get("shop") and s["code"] == b["shop"]) or \
                (b.get("client_id") and str(s.get("client_id")) == str(b["client_id"])):
            return s
    raise ValueError("В «Статистике Ozon» нет такого магазина")


def _utc(s):
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def last_ok(code):
    """{блок: когда начался последний удачный сбор, UTC}."""
    out = {}
    for n in NAMES:
        r = db.rows("SELECT MAX(started_at) t FROM run_methods WHERE shop=? AND collector=? AND status='ok'", (code, n))
        out[n] = r[0]["t"] if r else None
    return out


def _age(at):
    """Сколько минут прошло; неизвестно — None."""
    t = _utc(at)
    return None if t is None else max(0.0, (config.now_utc() - t).total_seconds() / 60)


def stocks_at(code, skus):
    """Когда последний раз узнали остатки этих товаров (UTC), по самому давнему. Товар, по которому Озон при запросе
    ничего не вернул (распродан), тоже считается спрошенным — иначе он вечно выглядел бы устаревшим."""
    from .collectors.stocks import asked_at
    q = ",".join("?" * len(skus))
    seen = {r["sku"]: r["t"] for r in db.rows(
        f"SELECT sku, MAX(snapshot_at) t FROM snap_stock_cluster WHERE shop=? AND sku IN ({q}) GROUP BY sku",
        (code, *skus))}
    ts = [max(seen.get(s) or "", asked_at(code, s) or "") for s in skus]
    return min(ts) if ts and all(ts) else None


def _errors(run_id, code):
    return [{"what": r["collector"], "error": r["error"]} for r in db.rows(
        "SELECT collector, error, status, outcome FROM run_methods WHERE run_id=? AND shop=?", (run_id, code))
        if r["status"] != "ok" and r["outcome"] != "parallel"]


def _collect(code, j):
    """Основные блоки: первый проход — устаревшие, дальше — остатки товаров, о которых спросили по ходу."""
    while True:
        try:
            extra = {"fresh": True}
            if j["skus"]:
                extra["skus"] = j["skus"]
            rep = runner.run(code, ",".join(j["names"]), trigger="fresh", extra=extra)
            errors = _errors(rep["run_id"], code)
        except Exception as e:
            log.exception("%s: сбор свежих данных не удался", code)
            errors = [{"what": "all", "error": "%s: %s" % (type(e).__name__, e)}]
        with _lock:
            j["errors"] += errors
            j["names"] = ()
            if not j["pending"]:
                j["running"] = False
                _ended[0] = time.monotonic()
                if j["report"]:                 # под тем же замком: status не должен увидеть «отчёта нет» между ними
                    _plan_report(code)
                return
            j.update(names=("stocks_cluster",), skus=sorted(j["pending"]), pending=set(), after=_last_run())


def _plan_report(code):
    """Отметить, что отчёт с оплатой покупателя собирается (под _lock)."""
    _reports[code] = {"running": True, "tried": config.iso(config.now_utc()), "error": None}


def _collect_report(code):
    r = _reports[code]
    try:
        rep = runner.run(code, REPORT, trigger="fresh", extra={"fresh": True})
        bad = _errors(rep["run_id"], code)
        r["error"] = bad[0]["error"] if bad else None
    except Exception as e:
        log.exception("%s: отчёт с оплатой покупателя не собран", code)
        r["error"] = "%s: %s" % (type(e).__name__, e)
    finally:
        with _lock:
            r["running"] = False
            _ended[0] = time.monotonic()


def _last_run():
    return db.rows("SELECT COALESCE(MAX(run_id), 0) n FROM runs")[0]["n"]


def _report_at(code):
    r = db.rows("SELECT MAX(started_at) t FROM run_methods WHERE shop=? AND collector=? AND status='ok'", (code, REPORT))
    return r[0]["t"] if r else None


def _report_due(code):
    """Отчёт устарел. Ни разу не собирался — нет: первый раз (год) его грузит ежедневный сбор."""
    age = _age(_report_at(code))
    tried = _age((_reports.get(code) or {}).get("tried"))
    return age is not None and age > REPORT_AGE_MIN and (tried is None or tried > MAX_AGE_MIN)


def start(b, wait=False):
    s = _shop(b)
    code = s["code"]
    if not s.get("api_key"):
        raise ValueError("У магазина в «Статистике Ozon» нет ключа")
    from .collectors import orders
    if not orders.first_load_done(code, ["FBO"]):
        raise ValueError("«Статистика Ozon» ещё не закончила первую загрузку заказов этого магазина")
    max_age = float(b["max_age"]) if b.get("max_age") is not None else MAX_AGE_MIN
    skus = sorted({int(x) for x in b.get("skus") or [] if str(x).isdigit()})[:1000]
    at = last_ok(code)
    if skus:
        at["stocks_cluster"] = stocks_at(code, skus)
    ages = {n: _age(v) for n, v in at.items()}
    stale = tuple(n for n in NAMES if ages[n] is None or ages[n] > max_age)
    report = bool(b.get("report")) and _report_due(code)
    j, only_report = None, False
    with _lock:
        cur = _jobs.get(code)
        if cur and cur["running"]:
            # сбор уже идёт; остатки этих товаров в него не входят — соберём следом
            covered = "stocks_cluster" in cur["names"] and (not cur["skus"] or set(skus) <= set(cur["skus"]))
            if skus and "stocks_cluster" in stale and not covered:
                cur["pending"] |= set(skus)
            cur["report"] = cur["report"] or report
        elif stale:
            j = _jobs[code] = {"names": stale, "skus": skus, "pending": set(), "report": report, "running": True,
                               "after": _last_run(), "errors": []}
        else:
            _jobs.pop(code, None)           # итог прошлой просьбы больше не показываем
            r = _reports.get(code)
            only_report = report and not (r and r["running"])
            if only_report:
                _plan_report(code)

    def work():
        try:
            if j:
                _collect(code, j)
            if only_report or (j and j["report"]):
                _collect_report(code)
        finally:
            with _lock:
                if j:                        # что бы ни случилось, сбор не остаётся «идущим» навсегда
                    j["running"] = False
            if not wait:
                db.close_all()
    if j or only_report:
        if wait:
            work()
        else:
            threading.Thread(target=work, daemon=True, name="fresh-" + code).start()
    return status({"shop": code})


def status(b):
    """ready — основные блоки закончены; errors — какие не собрались; report — отчёт с оплатой покупателя:
    {at, running, error} (running — ждёт очереди или собирается)."""
    code = _shop(b)["code"]
    at = last_ok(code)
    ages = [_age(v) for v in at.values()]
    with _lock:
        j = dict(_jobs.get(code) or {})
        j["errors"] = list(j.get("errors") or [])
        r = dict(_reports.get(code) or {})
    out = {"shop": code, "at": at, "age_min": None if None in ages else round(max(ages), 1), "ready": True,
           "running": bool(j.get("running")), "pct": None, "text": "", "errors": j["errors"],
           "report": {"at": _report_at(code), "error": r.get("error"),
                      "running": bool(r.get("running") or (j.get("running") and j.get("report")))}}
    if not j.get("running"):
        return out
    run = db.rows("SELECT run_id FROM runs WHERE trigger='fresh' AND shops=? AND what=? AND run_id>? ORDER BY run_id DESC "
                  "LIMIT 1", (code, ",".join(j["names"]), j["after"])) if j["names"] else []
    done = {x["collector"] for x in db.rows("SELECT collector FROM run_methods WHERE run_id=? AND shop=?",
                                            (run[0]["run_id"], code))} if run else set()
    out["ready"] = not j["pending"] and set(j["names"]) <= done
    if out["ready"]:
        if run:
            out["errors"] = out["errors"] + _errors(run[0]["run_id"], code)
        return out
    p = next((x for x in progress.snapshot().values() if run and x.get("run_id") == run[0]["run_id"]), None) or {}
    out["pct"] = round(100 * len(done) / max(1, len(j["names"])))
    out["text"] = p.get("step") or "Начинаю сбор"
    return out


def since_of(code, normal, now=None):
    """Начало короткой догрузки заказов: 2 ч до прошлого удачного сбора, но не меньше 36 ч и не раньше обычного."""
    now = now or config.now_utc()
    last = _utc(last_ok(code)["postings"])
    want = min([now - timedelta(hours=36)] + ([last - timedelta(hours=2)] if last else [normal]))
    return max(normal, want)
