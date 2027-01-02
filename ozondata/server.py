"""Веб-интерфейс (как у «Поставок Ozon»): HTTP-сервер на стандартной библиотеке + расписание в фоне."""
import html
import json
import logging
import mimetypes
import os
import re
import shutil
import signal
import sqlite3
import threading
import time
import traceback
import sys
import urllib.parse
import urllib.request
import datetime
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import backup, collectors, progress, competitors, config, db, export, groups, logs, precalc, probe, runner, scheduler, shops

sys.path.insert(0, config.ROOT)
import version  # noqa: E402

log = logging.getLogger("ozondata.server")
STATIC = os.path.join(config.ROOT, "static")
BG = {"probe": {}, "probe_prog": {}, "backup": {}, "collect": None}
PRECALC = precalc.Precalc()


def _bg(name, fn):
    def wrap():
        try:
            fn()
        except Exception:
            log.exception("Фоновая задача %s упала", name)
        finally:
            db.close_all()
    threading.Thread(target=wrap, daemon=True, name=name).start()


# ---------------- обновления ----------------
_upd = {"at": 0, "latest": None}


def latest_version():
    """Последняя версия на GitHub. Запрос идёт в фоне: страница не ждёт GitHub (до 8 с, если он недоступен)."""
    if time.time() - _upd["at"] >= 6 * 3600:
        _upd["at"] = time.time()
        threading.Thread(target=_fetch_latest, daemon=True, name="latest-version").start()
    return _upd["latest"]


def _fetch_latest():
    try:
        url = "https://raw.githubusercontent.com/%s/main/version.py" % version.REPO
        with urllib.request.urlopen(url, timeout=8) as r:
            m = re.search(r'VERSION\s*=\s*"([^"]+)"', r.read().decode("utf-8", "replace"))
            _upd["latest"] = m.group(1) if m else None
    except Exception:
        pass


# ---------------- API ----------------
def api_ping(_):
    return {"ok": True}


_stamp = {"conn": None, "path": None}
_stamp_lock = threading.Lock()


def db_version():
    """Меняется, когда в базу что-то записали: по нему пересчитывается посчитанное заранее.

    PRAGMA data_version растёт после чужой записи, но только в пределах одного соединения — поэтому оно
    своё и постоянное. Время изменения файлов не годится: WAL трогается и без новых данных.
    """
    with _stamp_lock:
        if _stamp["path"] != config.DB_PATH:
            if _stamp["conn"]:
                _stamp["conn"].close()
            db.connect()                                   # база создана и в режиме WAL
            _stamp["conn"] = sqlite3.connect(config.DB_PATH, check_same_thread=False, isolation_level=None)
            _stamp["path"] = config.DB_PATH
        return "%d.%d" % (os.getpid(), _stamp["conn"].execute("PRAGMA data_version").fetchone()[0])


def api_state(_):
    latest = latest_version()
    st = {
        "version": version.VERSION, "release_date": version.RELEASE_DATE,
        "latest": latest if latest and version.parse(latest) > version.parse(version.VERSION) else None,
        "changes": version.CHANGES[:8],
        "server": config.SERVER_MODE,
        "shops": [shops.public(s) for s in shops.all_shops()],
        "settings": config.settings(),
        "scheduler": scheduler.STATE,
        "current": runner.current(),
        "busy": bool(runner.busy_shops()),
        "busy_shops": runner.busy_shops(),
        "probe_running": [k for k, v in BG["probe"].items() if v],
        "shop_names": shops.all_names(),
        "groups": collectors.groups(),
        "now_msk": config.now_msk().strftime("%Y-%m-%d %H:%M"),
        "data_dir": config.DATA_DIR,
        "demo": os.environ.get("OZON_DATA_DEMO") == "1",
        # меняется, когда посчитано заново: страница выбрасывает то, что держит в памяти
        "data_stamp": "%d.%d" % (os.getpid(), PRECALC.generation) if PRECALC.active else db_version(),
    }
    st["overview"] = overview()
    return st


_counts_cache = {}


def _counts(code):
    """Сколько строк в основных таблицах — не чаще раза в минуту (страница спрашивает каждые 10 с,
    а COUNT(*) по снимкам цен за год читает сотни тысяч строк)."""
    hit = _counts_cache.get(code)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    counts = {}
    for t in ("dim_product", "snap_price", "snap_price_details"):
        counts[t] = db.rows("SELECT COUNT(*) AS n FROM %s WHERE shop=?%s"
                            % (t, " AND COALESCE(rfbs_only, 0)=0" if t == "dim_product" else ""), (code,))[0]["n"]
    counts["rfbs_only"] = db.rows("SELECT COUNT(*) AS n FROM dim_product WHERE shop=? AND rfbs_only=1",
                                  (code,))[0]["n"]
    _counts_cache[code] = (time.time(), counts)
    return counts


def overview():
    """По магазину: последние слоты, пропуски за 7 дней, сколько строк в основных таблицах."""
    out = {}
    week = (config.now_msk() - timedelta(days=7)).strftime("%Y-%m-%d")
    for s in shops.all_shops():
        code = s["code"]
        last = {}
        for kind in ("prices", "daily"):
            r = db.rows("SELECT slot, status FROM snapshot_slots WHERE shop=? AND kind=? ORDER BY slot DESC LIMIT 1",
                        (code, kind))
            last[kind] = r[0] if r else None
        missed = db.rows("""SELECT kind, COUNT(*) AS n FROM snapshot_slots WHERE shop=? AND status='missed'
                            AND slot >= ? GROUP BY kind""", (code, week))
        counts = _counts(code)
        out[code] = {"last": last, "missed": {m["kind"]: m["n"] for m in missed}, "counts": counts}
    return out


def api_progress(_):
    """Ход сбора и проверки доступа — страница спрашивает раз в 1–2 с, пока что-то идёт."""
    probe_p = {c: {"done": v.get("done", 0), "total": v.get("total", 1), "text": v.get("text", ""),
                   "elapsed": round(time.time() - v.get("began", time.time()))}
               for c, v in list(BG["probe_prog"].items())}
    return {"collect": progress.snapshot(), "probe": probe_p, "busy_shops": runner.busy_shops(),
            "stopping": runner.stopping()}


def api_shop_save(b):
    s = shops.save(b)
    return {"shop": shops.public(s)}


def api_shop_delete(b):
    shops.delete(b["code"])
    return {"ok": True}


def api_probe(b):
    targets = shops.resolve(b.get("shop") or "all")
    for s in targets:
        if BG["probe"].get(s["code"]):
            continue
        BG["probe"][s["code"]] = True

        def go(s=s):
            BG["probe_prog"][s["code"]] = {"done": 0, "total": 1, "text": "", "began": time.time()}

            def on_step(done, total, text, code=s["code"]):
                BG["probe_prog"][code] = dict(BG["probe_prog"].get(code) or {}, done=done, total=total, text=text)
            try:
                probe.run(s, on_step=on_step)
            finally:
                BG["probe"][s["code"]] = False
                BG["probe_prog"].pop(s["code"], None)
        _bg("probe-" + s["code"], go)
    return {"started": [s["code"] for s in targets]}


def api_probe_results(b):
    q = "SELECT * FROM probe_results"
    args = ()
    if b.get("shop"):
        q += " WHERE shop=?"
        args = (b["shop"],)
    return {"results": db.rows(q + " ORDER BY shop, seq", args)}


def api_collect(b):
    shop, what = b.get("shop") or "all", b.get("what") or "all"
    collectors.select(what)       # проверка названий до запуска
    # с 1.17.0 сборы идут параллельно, и у того же магазина тоже: лимит запросов к Озону общий на ключ,
    # а шаг, который уже идёт в другом сборе этого магазина, новый сбор не повторяет, а дожидается
    busy = runner.is_busy(shop)
    _bg("collect", lambda: runner.run(shop, what, trigger="manual"))
    return {"started": True, "parallel": busy}


def api_collect_stop(b):
    """Кнопка «Остановить»: run_id — один сбор, shop — все сборы магазина, ничего — все идущие сборы."""
    stopped = runner.stop(b.get("run_id"), b.get("shop"))
    return {"stopped": stopped}


def api_fresh(b):
    """Соседняя программа просит свежие заказы, остатки и цены магазина ({shop} или {client_id}, max_age — минут)."""
    from . import fresh
    return fresh.start(b)


def api_fresh_status(b):
    from . import fresh
    return fresh.status(b)


def api_supply(b):
    """Заявки на поставку FBO: что едет (SKU × кластер × дата) и срок поставки по кластерам — для «Поставок»."""
    from . import supply
    return supply.view(b["shop"])


def api_coverage(b):
    from . import coverage
    codes = [b["shop"]] if b.get("shop") else [x["code"] for x in shops.all_shops()]
    return {"items": [dict(x, shop=c) for c in codes for x in coverage.summary(c)]}


def api_runs(b):
    lim = int(b.get("limit") or 30)
    return {"runs": db.rows("SELECT * FROM runs ORDER BY run_id DESC LIMIT ?", (lim,))}


def api_run(b):
    return {"run": (db.rows("SELECT * FROM runs WHERE run_id=?", (b["run_id"],)) or [None])[0],
            "items": db.rows("SELECT * FROM run_methods WHERE run_id=? ORDER BY shop, started_at", (b["run_id"],))}


def api_slots(b):
    days = int(b.get("days") or 7)
    since = (config.now_msk() - timedelta(days=days)).strftime("%Y-%m-%d")
    return {"slots": db.rows("SELECT * FROM snapshot_slots WHERE slot >= ? ORDER BY shop, kind, slot", (since,))}


def api_tables(_):
    counts = db.counts()
    out = []
    for t in db.TABLES:
        out.append({"name": t["name"], "title": t["title"], "kind": t["kind"], "source": t["source"],
                    "period": t["period"], "key": t["key"], "rows": counts.get(t["name"], 0),
                    "columns": [{"name": c[0], "type": c[1], "desc": c[2]} for c in t["columns"]]})
    return {"tables": out}


def api_preview(b):
    t = db.TABLE_BY_NAME[b["table"]]
    cols = [c[0] for c in t["columns"]]
    where, args = [], []
    if b.get("shop") and "shop" in cols:
        where.append("shop=?")
        args.append(b["shop"])
    order = t["period"] or t["key"][0]
    rows = db.rows("SELECT * FROM %s%s ORDER BY %s DESC LIMIT 200" % (
        t["name"], (" WHERE " + " AND ".join(where)) if where else "", order), args)
    if "shop" in cols:          # людям — название магазина, а не внутренний ключ
        names = shops.all_names()
        for r in rows:
            r["shop"] = names.get(r["shop"], r["shop"])
    return {"columns": cols, "rows": rows}


_archive_lock = threading.Lock()


def api_export(b):
    with _archive_lock:
        return _export(b)


def _export(b):
    res = export.export(b.get("tables") or ["all"], b.get("format") or "csv", b.get("from") or None,
                        b.get("to") or None, b.get("shops") or None, b.get("decimal") or ",")
    res["download"] = "/exports/" + os.path.basename(res["zip"])
    return res


def api_bytime(b):
    """Выгрузка «По часам и минутам»."""
    from . import bytime
    with _archive_lock:
        r = bytime.export(b)
    r["download"] = "/exports/" + r["file"]
    return r


def api_export_fresh(b):
    """Перед выгрузкой: собрать нужное, если оно старше 30 минут. → {job} — ждать в /api/export/fresh/status."""
    from . import freshen
    return freshen.start(b)


def api_export_fresh_status(b):
    from . import freshen
    return freshen.status(b)


def api_alerts(b):
    from . import adalert
    if b.get("ui_url"):
        adalert.remember_ui(b["ui_url"])
    return {"alerts": adalert.active()}


def api_alerts_dismiss(b):
    from . import adalert
    return adalert.dismiss(b)


def api_backup_info(_):
    return backup.info()


def api_backup_start(b):
    """Собрать копию в фоне со шкалой; когда готово — /download/backup?job=…"""
    parts = backup.parse_parts(b.get("parts") or "")
    for jid, j in list(BG["backup"].items()):     # прошлую несказанную копию — удалить
        if j["state"] != "run":
            if j.get("path"):
                backup._remove(j["path"])
            BG["backup"].pop(jid, None)
    jid = "%x" % int(time.time() * 1000)
    job = {"state": "run", "done": 0, "total": 1, "text": "Начинаю", "began": time.time()}
    BG["backup"][jid] = job

    def on_step(done, total, text):
        job.update(done=done, total=total, text=text)

    def go():
        try:
            with _archive_lock:
                job["path"], job["name"], job["ctype"] = backup.make(parts, on_step=on_step)
            job.update(state="done", done=job["total"])
        except Exception as e:
            log.error("Ошибка резервной копии:\n%s", traceback.format_exc())
            job.update(state="error", error="%s: %s" % (type(e).__name__, e))
    _bg("backup-" + jid, go)
    return {"job": jid}


def api_backup_status(b):
    j = BG["backup"].get(str(b.get("job") or ""))
    if not j:
        return {"state": "gone"}
    return {"state": j["state"], "done": j["done"], "total": j["total"], "text": j["text"],
            "elapsed": round(time.time() - j["began"]), "error": j.get("error")}


def api_exports(_):
    return {"exports": export.list_exports()}


def api_groups(b):
    sch = config.settings()["schemes"]
    return {"groups": groups.listing(b["shop"], sch), "mode": groups.mode(), "modes": groups.MODES, "schemes": sch}


def api_groups_mode(b):
    groups.set_mode(b["mode"])
    return {"ok": True, "mode": groups.mode()}


def api_group_set(b):
    if "skus" in b:
        return {"ok": True, "n": groups.set_many(b["shop"], b["skus"], b.get("group") or "")}
    groups.set_manual(b["shop"], b["sku"], b.get("group") or "")
    return {"ok": True}


def api_group_rename(b):
    return {"ok": True, "n": groups.rename(b["shop"], b["from"], b.get("to") or "")}


def api_competitors(b):
    return {"items": competitors.listing(b["shop"], b.get("group")), "counts": competitors.counts(b["shop"])}


def api_competitor_save(b):
    return dict(competitors.save(b["shop"], b.get("group"), b.get("input"), b.get("note"), b.get("marketplace")),
                ok=True)


def api_competitor_active(b):
    competitors.set_active(b["shop"], b["group"], b["marketplace"], b["article"], b.get("active"))
    return {"ok": True}


def api_competitor_note(b):
    competitors.set_note(b["shop"], b["group"], b["marketplace"], b["article"], b.get("note"))
    return {"ok": True}


def api_competitor_delete(b):
    competitors.delete(b["shop"], b["group"], b["marketplace"], b["article"])
    return {"ok": True}


def api_analytics_meta(b):
    from . import mart
    shop = b.get("shop") or None
    fsql, fargs, _ = mart.scheme_filter(config.settings()["schemes"])
    q = "SELECT DISTINCT shop, sku, offer_id, name, group_key FROM mart_daily_sku WHERE 1=1" + fsql
    args = list(fargs)
    if shop:
        q += " AND shop=?"
        args.append(shop)
    return {"metrics": [{"id": m[0], "title": m[1], "unit": m[2],
                         "agg": "ratio" if isinstance(m[3], tuple) else m[3]} for m in mart.METRICS],
            "themes": [{"title": t, "metrics": [{"id": m, "short": short, "good": good} for m, short, good in ms]}
                       for t, ms in mart.THEMES],
            "skus": db.rows(q + " ORDER BY group_key, sku", args)}


def api_yesterday(b):
    from . import mart
    day = b.get("date") or (config.now_msk() - timedelta(days=1)).strftime("%Y-%m-%d")
    return mart.day_summary(day)


def api_analytics(b):
    from . import mart
    return mart.series(b.get("shop") or None, b["metric"], b["from"], b["to"], b.get("skus") or None,
                       b.get("group") or None, config.settings()["schemes"])


def api_analytics_overview(b):
    from . import mart
    return mart.overview(b.get("shop") or None, b["metrics"], b["from"], b["to"], b.get("keys") or None,
                         config.settings()["schemes"])


def api_settings(b):
    old = config.settings().copy()
    s = config.save_settings(b)
    if any(old.get(k) != s.get(k) for k in ("event_windows_hours", "event_price_pct", "event_buyer_pct", "stock_low_days",
                            "promo_drop_pct", "event_competitor_pct", "start_rule", "ads_alert_on",
                            "ads_alert_factor", "ads_alert_min_rub", "ads_alert_days")):
        from . import runner
        _queue_rebuild("events", lambda: [runner.derived(x["code"]) for x in shops.all_shops()])
    if s.get("schemes") != old.get("schemes"):
        _queue_rebuild("schemes", _rebuild_all_marts)
    return {"settings": s}


# поднять, когда меняется расчёт витрины (а не только колонки) — после обновления она пересчитается за всё собранное
MART_LOGIC = 5   # 1 — штуки и себестоимость без отдельных начислений за логистику (1.21.x);
#               2 — продажи по оплате покупателя + баллы, реклама по русскому описанию типа (1.21.3);
#               3 — расход «оплата за заказ» из JSON «все товары» (adv_money_spent, 1.23.1);
#               4 — реклама в дни без начислений и штуки одинаковых товаров в начислении, возвраты карт и флешек
#                   и списанное (2.13.0)
#               5 — начисления без rFBS вместе с их итогом, названия рекламы во множественном числе (2.17.2)


def _mart_signature():
    t = next(t for t in db.TABLES if t["name"] == "mart_daily_sku")
    return ",".join(sorted(c[0] for c in t["columns"])) + "|logic=%d" % MART_LOGIC


def _rebuild_if_new_metrics():
    """В новой версии в витрине появились показатели — пересчитать её за всё собранное, иначе новые колонки
    заполнятся только за последние дни при следующем сборе (а в «Аналитике» — «Нет данных»)."""
    path = os.path.join(config.DATA_DIR, "mart_columns.txt")
    sig = _mart_signature()
    try:
        with open(path, encoding="utf-8") as f:
            if f.read().strip() == sig:
                return
    except OSError:
        pass
    log.info("В витрине новые показатели — пересчитываю её за всё собранное")
    from . import rfbs
    for s in shops.all_shops():
        rfbs.recheck_accruals(s["code"])
    _rebuild_all_marts()
    with open(path, "w", encoding="utf-8") as f:
        f.write(sig)
    log.info("Витрина пересчитана")


def _guarded_rebuild():
    t0 = time.monotonic()
    try:
        from .collectors import ads
        ads.fix_cpo_rows()
    except Exception:
        log.exception("Исправление строк «оплата за заказ» не удалось")
    try:
        _rebuild_if_new_metrics()
    except Exception:
        log.exception("Пересчёт витрины после обновления не удался")
    # журнал событий и скидка Озона появились в новой версии — посчитать по уже собранному, не дожидаясь сбора.
    # Один раз на версию: если партий скидки нет (не заданы группы), не пересчитывать на каждом запуске.
    from . import runner
    mark = os.path.join(config.DATA_DIR, "derived_version.txt")
    try:
        with open(mark, encoding="utf-8") as f:
            done = f.read().strip() == version.VERSION
    except OSError:
        done = False
    if not done:
        for s in shops.all_shops():
            try:
                if not db.rows("SELECT 1 FROM discount_batch WHERE shop=? LIMIT 1", (s["code"],)) and \
                        db.rows("SELECT 1 FROM hist_posting_item WHERE shop=? LIMIT 1", (s["code"],)):
                    runner.derived(s["code"])
            except Exception:
                log.exception("Журнал событий %s не посчитался", s["code"])
        try:
            with open(mark, "w", encoding="utf-8") as f:
                f.write(version.VERSION)
        except OSError:
            pass
    if time.monotonic() - t0 > 1:
        log.info("Пересчёт после обновления занял %.0f с", time.monotonic() - t0)


def _rebuild_all_marts():
    """Схемы поменялись или в витрине новые показатели — пересчитать за всё, что собрано.

    По две недели, начиная с последних дней: свежие дни в «Аналитике» готовы через секунды, а между частями
    база свободна для сбора и страницы (пересчёт года одним куском держал память и запись минутами).
    """
    from . import mart
    today = config.now_msk().date()
    for s in shops.all_shops():
        t0 = time.monotonic()
        try:
            first = db.rows("""SELECT MIN(d) d FROM (SELECT MIN(date_msk) d FROM hist_posting_item WHERE shop=?
                               UNION ALL SELECT MIN(date_msk) FROM mart_daily_sku WHERE shop=?)""",
                            (s["code"], s["code"]))
            first = (first and first[0]["d"]) or None
            if not first:
                mart.rebuild(s["code"])
                continue
            mart.rebuild(s["code"], first, today.isoformat())
            log.info("%s: витрина пересчитана с %s за %.0f с", s["code"], first, time.monotonic() - t0)
        except Exception:
            log.exception("Витрина %s не пересчиталась", s["code"])


def api_events(b):
    from . import events
    return events.listing(b)


def api_event_save(b):
    from . import events
    return {"ok": True, "event_key": events.save_manual(b)}


def api_event_delete(b):
    from . import events
    events.delete_manual(b["shop"], b["event_key"])
    return {"ok": True}


def api_discount(b):
    from . import discount
    return discount.view(b)


def api_discount_launch(b):
    from . import discount
    discount.set_launch(b["shop"], b["group"], b.get("date") or "")
    return {"ok": True}


def api_derived_rebuild(b):
    from . import runner
    for s in shops.all_shops():
        if not b.get("shop") or b["shop"] == s["code"]:
            runner.derived(s["code"])
    return {"ok": True}


def api_finance(b):
    from . import finance, finance_precompute
    shop, start, end = b["shop"], b["from"], b["to"]
    with _fin_guard:
        if "fin-" + shop in _fin_active:
            return {"waiting": "Обновляем себестоимость и налоги…"}
    c = db.connect()
    with c:
        c.execute("BEGIN")
        args = shop, start, end
        info = db.rows("""SELECT count(*) n, MAX(mart_pending) pending FROM fin_days
                          WHERE shop=? AND date_msk BETWEEN ? AND ?""", args)[0]
        busy = shop in runner.busy_shops()
        skip = finance_precompute.not_in_mart(*args) if info["pending"] else set()
        if len(skip) >= info["n"]:
            if busy:
                return {"waiting": "Идёт сбор данных…"}
            if skip:
                return {"notice": "Сбор прерван. Запустите сбор финансов для завершения расчёта."}
            return {"notice": "За выбранный период начисления ещё не загружены."}
        amounts, pending, old = finance_precompute.read(*args, skip=skip)
        if pending:
            finance_precompute.wake.set()
            return {"waiting": "Готовим отчёт. Осталось дней — %d" % pending,
                    "done": info["n"] - pending, "total": info["n"]}
        days = (datetime.date.fromisoformat(end) - datetime.date.fromisoformat(start)).days + 1
        summary = finance.summary(*args, prepared=amounts,
                                  sums=lambda lo, hi: finance_precompute.read(shop, lo, hi, skip=skip)[0])
        items = finance.by_items(*args, b.get("level") or "group")
        out = {"summary": summary, "items": items, "outside": finance.outside(summary, items),
               "missing": max(0, days - info["n"]), "tax_modes": finance.TAX_MODES}
        if skip or old:        # отчёт не прячем: показываем, что есть, и говорим, чего не хватает
            out["updating"] = {"busy": busy, "skipped": len(skip), "old": old}
        return out


def api_finance_costs(b):
    from . import finance
    return {"items": finance.cost_list(b["shop"])}


_fin_guard = threading.Lock()
_fin_active = set()
_fin_pending = set()


def _fin_rebuild(code):
    from . import finance
    _queue_rebuild("fin-" + code, lambda: finance.rebuild_mart(code))


def _queue_rebuild(code, fn):
    """При нескольких правках оставляем один повтор с последними настройками."""
    with _fin_guard:
        if code in _fin_active:
            _fin_pending.add(code)
            return
        _fin_active.add(code)

    def refresh():
        while True:
            _safe(fn)
            with _fin_guard:
                if code not in _fin_pending:
                    _fin_active.discard(code)
                    return
                _fin_pending.remove(code)

    threading.Thread(target=refresh, daemon=True, name=code).start()


def _safe(fn, *a):
    try:
        fn(*a)
    except Exception:
        log.exception("Пересчёт не удался")
    finally:
        db.close_all()


def api_finance_costs_save(b):
    from . import finance
    n = finance.set_costs(b["shop"], b.get("items") or [])
    _fin_rebuild(b["shop"])
    return {"ok": True, "n": n}


def api_finance_supplies(b):
    from . import finance, lots
    return {"orders": lots.listing(b["shop"], finance.costs(b["shop"]))}


def api_finance_supplies_save(b):
    from . import lots
    n = lots.save(b["shop"], b.get("items") or [])
    _fin_rebuild(b["shop"])
    return {"ok": True, "n": n}


def api_shop_tax(b):
    t = shops.set_tax(b["code"], b.get("tax") or {})
    _fin_rebuild(b["code"])
    return {"ok": True, "tax": t}


def api_log(b):
    return {"lines": logs.tail(int(b.get("lines") or 400))}


ROUTES = {
    "/api/ping": api_ping, "/api/state": api_state,
    "/api/shop/save": api_shop_save, "/api/shop/delete": api_shop_delete,
    "/api/probe": api_probe, "/api/probe/results": api_probe_results,
    "/api/collect": api_collect, "/api/collect/stop": api_collect_stop, "/api/runs": api_runs, "/api/coverage": api_coverage, "/api/supply": api_supply, "/api/fresh": api_fresh, "/api/fresh/status": api_fresh_status, "/api/run": api_run, "/api/slots": api_slots,
    "/api/tables": api_tables, "/api/preview": api_preview,
    "/api/export": api_export, "/api/exports": api_exports, "/api/bytime": api_bytime,
    "/api/export/fresh": api_export_fresh, "/api/export/fresh/status": api_export_fresh_status,
    "/api/groups": api_groups, "/api/groups/mode": api_groups_mode, "/api/group/set": api_group_set, "/api/group/rename": api_group_rename,
    "/api/competitors": api_competitors, "/api/competitor/save": api_competitor_save,
    "/api/competitor/active": api_competitor_active, "/api/competitor/note": api_competitor_note,
    "/api/competitor/delete": api_competitor_delete,
    "/api/analytics/meta": api_analytics_meta, "/api/analytics": api_analytics,
    "/api/analytics/overview": api_analytics_overview, "/api/yesterday": api_yesterday,
    "/api/settings": api_settings, "/api/log": api_log,
    "/api/events": api_events, "/api/event/save": api_event_save, "/api/event/delete": api_event_delete,
    "/api/discount": api_discount, "/api/discount/launch": api_discount_launch,
    "/api/derived/rebuild": api_derived_rebuild,
    "/api/finance": api_finance, "/api/finance/costs": api_finance_costs,
    "/api/finance/costs/save": api_finance_costs_save,
    "/api/finance/supplies": api_finance_supplies, "/api/finance/supplies/save": api_finance_supplies_save, "/api/shop/tax": api_shop_tax,
    "/api/backup/info": api_backup_info, "/api/backup/start": api_backup_start,
    "/api/backup/status": api_backup_status, "/api/progress": api_progress,
    "/api/alerts": api_alerts, "/api/alerts/dismiss": api_alerts_dismiss,
}

# «Понятно» на плашке о рекламе нажимают и в соседних программах: их страница шлёт запрос сюда из браузера
CORS = ("/api/alerts", "/api/alerts/dismiss")


def api_backup_info(_):
    return backup.info()


SLOW = 10      # с: ответ страницы дольше — строка в журнале


class Handler(BaseHTTPRequestHandler):
    server_version = "ozon-data"

    def finish(self):
        try:
            super().finish()
        finally:
            db.close_all()  # не ждать сборщика мусора для SQLite-кэша потока запроса

    def log_message(self, *a):
        pass

    def _send(self, code, data, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(data, (dict, list)):
            data = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        elif isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if self.path.split("?")[0] in CORS:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204 if self.path.split("?")[0] in CORS else 404)
        if self.path.split("?")[0] in CORS:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _file(self, path, name=None, ctype=None):
        ctype = ctype or mimetypes.guess_type(path)[0] or "application/octet-stream"
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        if name:
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 1024 * 1024)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/api/ping":
            return self._send(200, api_ping(None))
        if p in ("/", "/index.html"):
            return self._file(os.path.join(STATIC, "index.html"), ctype="text/html; charset=utf-8")
        if p.startswith("/exports/"):
            name = os.path.basename(p)
            path = os.path.join(config.EXPORT_DIR, name)
            ctype = export.SERVED.get(os.path.splitext(name)[1])
            if ctype and os.path.isfile(path):
                return self._file(path, name, ctype)
            return self._send(404, {"error": "нет файла"})
        if p == "/alerts/dismiss":
            # «Понятно, скрыть везде» из уведомления Windows (программа «Уведомления Ozon») — открывается в браузере
            from . import adalert
            q = urllib.parse.parse_qs(self.path.partition("?")[2])
            r = adalert.dismiss({"all": True} if q.get("all") else {"ids": q.get("id") or []})
            left = len(r["alerts"])
            return self._send(200, """<!doctype html><meta charset="utf-8"><title>Скрыто</title>
<body style="font:16px system-ui,sans-serif;max-width:560px;margin:60px auto;color:#1d2a25">
<h2>Уведомление скрыто во всех программах</h2><p>%s</p><p><a href="/">Открыть «Статистику Ozon»</a></p>
<p style="color:#777">Эту вкладку можно закрыть.</p></body>""" % (
                "Других уведомлений нет." if not left else "Ещё уведомлений: %d — они на плашке в программах." % left),
                ctype="text/html; charset=utf-8")
        if p == "/download/stockflow":
            from . import stockflow
            q = {k: v[0] for k, v in urllib.parse.parse_qs(self.path.partition("?")[2]).items()}
            try:
                path = stockflow.make_xlsx(q.get("group"), q.get("shop") or None, int(q.get("days") or 7))
            except ValueError as e:
                return self._send(400, "<!doctype html><meta charset='utf-8'><p>%s</p>" % html.escape(str(e)),
                                  ctype="text/html; charset=utf-8")
            try:
                return self._file(path, "stock_flow_%s.xlsx" % config.now_msk().strftime("%Y-%m-%d_%H-%M"))
            finally:
                os.remove(path)
        if p == "/download/ozon.db":
            return self._backup(["db"])
        if p == "/download/backup":
            q = urllib.parse.parse_qs(self.path.partition("?")[2])
            if q.get("job"):
                j = BG["backup"].pop(q["job"][0], None)
                if not j or j["state"] != "done":
                    return self._send(404, {"error": "копия не готова или уже скачана"})
                try:
                    return self._file(j["path"], j["name"], j["ctype"])
                finally:
                    backup._remove(j["path"])
            return self._backup((q.get("parts") or [""])[0])
        f = os.path.normpath(os.path.join(STATIC, p.lstrip("/")))
        if f.startswith(STATIC + os.sep) and os.path.isfile(f):
            return self._file(f)
        return self._send(404, {"error": "not found"})

    def _backup(self, parts):
        """Резервная копия: только база → .db, иначе zip. Временный файл удаляется после отдачи."""
        try:
            path, name, ctype = backup.make(parts)
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            log.error("Ошибка резервной копии:\n%s", traceback.format_exc())
            return self._send(500, {"error": "%s: %s" % (type(e).__name__, e)})
        try:
            return self._file(path, name, ctype)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def do_POST(self):
        p = self.path.split("?")[0]
        fn = ROUTES.get(p)
        if not fn:
            return self._send(404, {"error": "нет такого действия"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
            t0 = time.monotonic()
            try:
                return self._send(200, PRECALC.serve(p, body, fn))
            finally:
                if time.monotonic() - t0 > SLOW:
                    log.warning("Медленный ответ %s: %.0f с", p, time.monotonic() - t0)
                if p in precalc.CHANGES:
                    PRECALC.invalidate()
        except (ValueError, KeyError) as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            log.error("Ошибка %s:\n%s", p, traceback.format_exc())
            return self._send(500, {"error": "%s: %s" % (type(e).__name__, e)})


_finance_stop = threading.Event()


def _stop(signum, _frame):
    """docker stop / compose up: быстро и аккуратно выйти, не дожидаясь принудительной остановки через 60 с.

    Текущая запись в базу дописывается (берём блокировку записи), идущий сбор помечается «прерван»,
    журнал базы (WAL) сбрасывается в файл — следующий запуск открывает базу сразу.
    Прерванный сбор безопасен: следующий доберёт то, что не успел (заказы за год, витрину).
    """
    _finance_stop.set()
    log.info("Получен сигнал остановки (%s) — завершаю работу", signum)
    t0 = time.monotonic()
    try:
        # не дольше нескольких секунд: долгую запись (пересчёт витрины) ждать незачем — она откатится,
        # а следующий запуск её повторит; Docker же ждёт выхода до stop_grace_period
        c = sqlite3.connect(config.DB_PATH, timeout=5, isolation_level=None)
        c.execute("BEGIN IMMEDIATE")
        c.execute("""UPDATE runs SET status='interrupted', finished_at=?,
                     summary=COALESCE(summary, 'Прерван: программу остановили или обновили')
                     WHERE status='running'""", (config.iso(config.now_utc()),))
        c.execute("COMMIT")
        # PASSIVE не ждёт читателей (TRUNCATE ждал их до 20 с); что не перенеслось — перенесётся при запуске
        c.execute("PRAGMA wal_checkpoint(PASSIVE)")
        c.close()
    except Exception as e:
        log.warning("База закрыта без отметки прерванного сбора: %s", e)
    log.info("Остановка за %.1f с", time.monotonic() - t0)
    logging.shutdown()
    os._exit(0)


def main():
    t0 = time.monotonic()
    logs.setup()
    config.ensure_dirs()
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8765"))
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    signal.signal(signal.SIGTERM, _stop)
    # страница открывается сразу; запросы к данным подождут, пока база откроется (при первом запуске
    # новой версии она может достраивать индексы)
    threading.Thread(target=srv.serve_forever, daemon=True, name="http").start()
    backup.cleanup()   # временные файлы копий от прерванных скачиваний
    db.connect()
    stale = db.rows("SELECT run_id FROM runs WHERE status='running'")
    if stale:   # сбор шёл, когда программу остановили без предупреждения
        db.connect().execute("""UPDATE runs SET status='interrupted', summary=COALESCE(summary,
                                'Прерван: программа была остановлена') WHERE status='running'""")
    shops.sync_dim()            # dim_shop заполняется сразу после обновления, не дожидаясь сбора
    from . import finance_precompute
    _bg("mart-upgrade", _guarded_rebuild)
    _bg("finance-days", lambda: finance_precompute.run(_finance_stop))
    _bg("precalc", lambda: PRECALC.run(_finance_stop, ROUTES, db_version))
    if os.environ.get("OZON_DATA_NO_SCHEDULER") != "1":
        scheduler.start()
    log.info("Статистика Ozon %s%s слушает http://%s:%d/, данные: %s (запуск %.1f с)", version.VERSION,
             " (сервер)" if config.SERVER_MODE else "", host, port, config.DATA_DIR, time.monotonic() - t0)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        _finance_stop.set()
        finance_precompute.wake.set()
