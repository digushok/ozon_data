"""Свежие данные перед выгрузкой (2.14.0): что старше MAX_AGE_MIN минут — сначала собрать, потом отдавать файл.

Собираются только блоки, нужные этой выгрузке, и только если сбор может изменить выбранный период: снимки прошедших
дней задним числом не меняются, а историю Озон перекачивает за последние дни (WINDOW). Страница просит start(), ждёт
status() и скачивает файл; не получилось собрать — файл всё равно отдаётся, а в пояснении видно, что не обновилось.

Витрина и события пересчитываются, только если в выгрузке есть эти таблицы (extra «mart»).
"""
import logging
import threading
import time
from datetime import date, datetime, timedelta

from . import bytime, collectors, config, db, progress, runner, shops, stockflow
from .fresh import _utc

log = logging.getLogger("ozondata.freshen")

MAX_AGE_MIN = 30
# за сколько последних дней блок перекачивает историю (или history_days, если больше); старше — не изменится
WINDOW = {"postings": 30, "fbo_report": 30, "returns": 30, "reviews": 30, "questions": 30, "disposals": 45,
          "finance": 14, "supply_orders": 120, "ads_today": 1, "local_sale": 2, "analytics": 3}
# таблица → блоки сверх тех, что пишут её сами
ALSO = {"hist_posting": ["fbo_report"], "hist_posting_item": ["fbo_report"], "stock_log": ["stocks_cluster"],
        "dim_cost_cabinet": ["prices"], "ads_alert": ["ads_campaigns", "ads_today"]}
# посчитано программой почти из всего собранного: нужны и сами блоки, и пересчёт
COUNTED = {"mart_daily_sku", "events", "event_windows", "discount_batch", "batch_start", "discount_curve",
           "discount_recent", "discount_event_effect", "ads_alert", "dim_cost_cabinet"}
FROM_ALL = COUNTED - {"ads_alert", "dim_cost_cabinet"}
BLOCKS = {"orders": ["postings"], "paid": ["postings", "fbo_report"], "returns": ["returns"], "reviews": ["reviews", "questions"],
          "stock": ["stocks_cluster"], "prices": ["prices", "price_details"], "ads": ["ads_campaigns", "ads_today"]}
# «Цены» «Поставок» просят заказы за полтора дня, отчёт за два и остатки части товаров — это не полный сбор
PARTIAL = ("postings", "fbo_report", "stocks_cluster")
KEEP = 3600                 # с: сколько помнить законченную просьбу
_jobs = {}
_lock = threading.Lock()


def _registry():
    return {c.name: c for c in collectors.load_all() if c.api not in collectors.PUBLIC}


def _day(s):
    return datetime.combine(date.fromisoformat(str(s)[:10]), datetime.min.time(), config.MSK)


def _table_needs(tables, d_to):
    """→ {блок: по какое время нужен (None — по сейчас)}, нужен ли пересчёт."""
    reg = _registry()
    if not tables or tables == ["all"]:
        tables = [t["name"] for t in db.TABLES if t["kind"] != "service"]
    end = _day(d_to) + timedelta(days=1) if d_to else None
    out = {}
    for t in tables:
        if t not in db.TABLE_BY_NAME:
            raise ValueError("Нет таблицы %s" % t)
        names = [n for n, c in reg.items() if t in c.tables or (t in FROM_ALL and c.name != "ad_control")] + ALSO.get(t, [])
        z = end if db.TABLE_BY_NAME[t]["period"] else None      # без периода выгружается целиком, как есть сейчас
        for n in names:
            old = out.get(n, z)
            out[n] = max(old, z) if old and z else None
    return out, bool(set(tables) & COUNTED)


def needs(b):
    """Что нужно выгрузке: ({блок: по какое время}, нужен ли пересчёт витрины). Заодно проверяет сам запрос."""
    kind = b.get("kind")
    if kind == "tables":
        return _table_needs(b.get("tables"), b.get("to"))
    if kind == "bytime":
        step, _by, _fmt, blocks, _t0, t1, _tokens = bytime._clean(b)
        names = {"postings", "fbo_report"} if step == bytime.LIST else {n for k in blocks for n in BLOCKS[k]}
        return dict.fromkeys(names, datetime.fromtimestamp(t1, config.MSK)), False
    if kind == "stockflow":
        stockflow.find_group(b.get("group"), b.get("shop") or None)
        return dict.fromkeys(("stocks_cluster", "postings", "returns", "supply_orders")), False
    raise ValueError("Выгрузка: tables, bytime или stockflow")


def last(code, name, mart=False):
    """Когда блок последний раз собран (или выяснено, что к нему нет доступа), UTC; ни разу — None."""
    skip = {"fresh"} if name in PARTIAL else set()
    if mart:
        skip |= {"fresh", "export"}           # после них витрина не пересчитывалась
    q = ",".join("?" * len(skip))
    r = db.rows("""SELECT MAX(m.started_at) t FROM run_methods m LEFT JOIN runs r ON r.run_id=m.run_id WHERE m.shop=? AND
                   m.collector=? AND (m.status='ok' OR m.outcome IN ('no_access','not_configured'))
                   AND COALESCE(r.trigger,'') NOT IN (%s)""" % q, (code, name, *sorted(skip)))
    return _utc(r[0]["t"]) if r and r[0]["t"] else None


def stale(code, want, mart=False):
    """→ (что собрать сейчас, что ещё ни разу не собиралось)."""
    reg, now = _registry(), config.now_utc()
    hist = int(config.settings()["history_days"])
    todo, never = [], []
    for n in sorted(want, key=lambda n: reg[n].order):
        z, at = want[n], last(code, n, mart)
        if at is None:
            if last(code, n) is None:           # первая загрузка — за год, её делает обычный сбор
                never.append(n)
                continue
            at = now - timedelta(days=1)
        if now - at < timedelta(minutes=MAX_AGE_MIN):
            continue
        if z is not None:
            if reg[n].kind == "snapshot" and z <= at:
                continue
            days = WINDOW[n] if n in ("ads_today", "local_sale", "analytics") else max(hist, WINDOW.get(n, 0))
            if reg[n].kind == "history" and z <= _day((now.astimezone(config.MSK) - timedelta(days=days)).date()):
                continue
        todo.append(n)
    return todo, never


def _titles(names):
    reg = _registry()
    return [reg[n].title.split(" (")[0] for n in names]


def _collect(j, code, names, mart):
    s = j["shops"][code]
    bad = []
    try:
        rep = runner.run(code, ",".join(names), trigger="export_mart" if mart else "export", extra={"export": True, "mart": mart})
        if rep["status"] == "stopped":
            bad.append("сбор остановлен")
        reg = _registry()
        bad += ["%s (%s)" % (reg[r["collector"]].title, str(r["error"] or "ошибка")[:120]) for r in rep["items"]
                if r["status"] == "error"]
    except Exception as e:
        log.exception("%s: сбор перед выгрузкой не удался", code)
        bad.append("%s: %s" % (type(e).__name__, e))
    finally:
        s["done"] = True
        if bad:
            j["notes"].append("%s: перед выгрузкой не обновилось — %s. В файле данные прошлого сбора."
                              % (shops.all_names().get(code, code), "; ".join(bad)))


def start(b, wait=False):
    """→ {job: None, если всё свежее, titles, notes}"""
    want, mart = needs(b)
    codes = b.get("shops") or ([b["shop"]] if b.get("shop") else None)
    j = {"shops": {}, "notes": [], "began": time.monotonic(), "after": db.rows("SELECT COALESCE(MAX(run_id),0) n FROM runs")[0]["n"]}
    names = shops.all_names()
    for s in shops.all_shops(enabled_only=True):
        if (codes and s["code"] not in codes) or not s.get("api_key"):
            continue
        todo, never = stale(s["code"], want, mart)
        if never:
            j["notes"].append("%s: ещё не собиралось — %s." % (names.get(s["code"], s["code"]), ", ".join(_titles(never))))
        if todo:
            j["shops"][s["code"]] = {"names": todo, "what": ",".join(todo), "done": False}
    if not j["shops"]:
        return {"job": None, "titles": [], "notes": j["notes"]}
    with _lock:
        for k in [k for k, x in _jobs.items() if all(s["done"] for s in x["shops"].values())
                  and time.monotonic() - x["began"] > KEEP]:
            _jobs.pop(k)
        jid = "%x" % time.time_ns()
        _jobs[jid] = j
    ts = [threading.Thread(target=_collect, args=(j, code, s["names"], mart), daemon=True, name="export-" + code)
          for code, s in j["shops"].items()]
    for t in ts:
        t.start()
    for t in ts if wait else ():
        t.join()
    todo = {n for s in j["shops"].values() for n in s["names"]}
    return {"job": jid, "titles": _titles(sorted(todo, key=lambda n: _registry()[n].order)), "notes": list(j["notes"])}


def status(b):
    j = _jobs.get(str(b.get("job") or ""))
    if not j:                       # программу перезапустили — страница скачает то, что есть в базе
        return {"state": "gone", "notes": ["Сбор перед выгрузкой прервался, в файле данные прошлого сбора."]}
    out = {"state": "done" if all(s["done"] for s in j["shops"].values()) else "run", "pct": 100, "left": None, "text": "",
           "elapsed": round(time.monotonic() - j["began"]), "notes": list(j["notes"])}
    if out["state"] == "done":
        return out
    snap = progress.snapshot().values()
    pcts, lefts = [], []
    for code, s in j["shops"].items():
        p = None if s["done"] else next((x for x in snap if x.get("shop") == code and x.get("what") == s["what"]
                                         and (x.get("run_id") or 0) > j["after"]), {})
        pcts.append(100 if p is None else p.get("pct") or 0)
        if p:
            lefts.append(p.get("left"))
            out["text"] = p.get("step") or out["text"]
    out["pct"] = min(99, round(sum(pcts) / len(pcts)))
    out["left"] = max(lefts) if lefts and None not in lefts else None
    return out
