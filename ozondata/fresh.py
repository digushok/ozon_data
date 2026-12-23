"""Свежие данные по просьбе соседней программы («Поставки», вкладка «Цены»): заказы, остатки и цены одного магазина.

Соседу не нужны свои запросы к Озону: он просит /api/fresh, ждёт ready в /api/fresh/status и читает ту же базу.
Сбор короткий: заказы — с прошлого успешного сбора (с запасом, не меньше FRESH_HOURS), витрина — за вчера и сегодня
(её сосед не ждёт). Год истории, 30 дней статусов и все расчёты — по-прежнему в ежедневном сборе.
"""
import logging
import threading
from datetime import datetime, timedelta, timezone

from . import config, db, progress, runner, shops

log = logging.getLogger("ozondata.fresh")

NAMES = ("postings", "stocks_cluster", "prices")
MAX_AGE_MIN = 10          # данные не старше — повторно не собираем
_lock = threading.Lock()
_jobs = {}                # код магазина → {"started": UTC, "running": bool, "error": str|None}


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


def _age_min(at):
    """Возраст самого старого из трёх блоков, минут; чего-то нет — None."""
    ts = [_utc(v) for v in at.values()]
    if not all(ts):
        return None
    return max(0.0, (config.now_utc() - min(ts)).total_seconds() / 60)


def stocks_at(code, skus):
    """Самый старый из последних снимков остатков этих товаров (UTC) — после частичного сбора время блока не годится."""
    q = ",".join("?" * len(skus))
    r = db.rows(f"SELECT MIN(t) t FROM (SELECT MAX(snapshot_at) t FROM snap_stock_cluster WHERE shop=? AND sku IN "
                f"({q}) GROUP BY sku)", (code, *skus))
    return r[0]["t"] if r else None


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
    age = _age_min(at)
    with _lock:
        j = _jobs.get(code)
        if j and j["running"]:
            return status({"shop": code})
        if age is not None and age <= max_age:
            _jobs.pop(code, None)           # итог прошлой просьбы больше не показываем
            return status({"shop": code})
        j = _jobs[code] = {"started": config.iso(config.now_utc()), "running": True, "error": None}

    def work():
        try:
            runner.run(code, ",".join(NAMES), trigger="fresh", extra=dict({"fresh": True}, **({"skus": skus} if skus else {})))
        except Exception as e:
            log.exception("%s: сбор свежих данных не удался", code)
            j["error"] = "%s: %s" % (type(e).__name__, e)
        finally:
            j["running"] = False
            if not wait:
                db.close_all()
    if wait:
        work()
    else:
        threading.Thread(target=work, daemon=True, name="fresh-" + code).start()
    return status({"shop": code})


def status(b):
    """ready — все три блока закончены (витрина может ещё считаться); errors — какие блоки не собрались."""
    code = _shop(b)["code"]
    at = last_ok(code)
    age = _age_min(at)
    j = _jobs.get(code)
    out = {"shop": code, "at": at, "age_min": None if age is None else round(age, 1), "ready": True, "running": False,
           "pct": None, "text": "", "errors": []}
    if not j:
        return out
    run = db.rows("SELECT run_id FROM runs WHERE trigger='fresh' AND shops=? AND started_at>=? ORDER BY run_id DESC "
                  "LIMIT 1", (code, j["started"]))
    rows = db.rows("SELECT collector, status, error, outcome FROM run_methods WHERE run_id=? AND shop=?",
                   (run[0]["run_id"], code)) if run else []
    done = {r["collector"] for r in rows}
    out["running"] = j["running"]
    out["ready"] = not j["running"] or set(NAMES) <= done
    out["errors"] = [{"what": r["collector"], "error": r["error"]} for r in rows
                     if r["status"] != "ok" and r["outcome"] != "parallel"]
    if j["error"]:
        out["errors"].append({"what": "all", "error": j["error"]})
    if not out["ready"]:
        p = next((x for x in progress.snapshot().values() if run and x.get("run_id") == run[0]["run_id"]), None) or {}
        out["pct"] = round(100 * len(done) / len(NAMES))
        out["text"] = p.get("step") or "Начинаю сбор"
    return out


def since_of(code, normal, now=None):
    """Начало короткой догрузки заказов: 2 ч до прошлого удачного сбора, но не меньше 36 ч и не раньше обычного."""
    now = now or config.now_utc()
    last = _utc(last_ok(code)["postings"])
    want = min([now - timedelta(hours=36)] + ([last - timedelta(hours=2)] if last else [normal]))
    return max(normal, want)
