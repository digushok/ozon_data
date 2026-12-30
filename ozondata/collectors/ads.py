"""Реклама (Performance API): кампании, расход по дням, «оплата за клик» по товарам, «оплата за заказ» по заказам.

Каждый день перекачиваются последние history_days дней (данные за последние дни Озон досчитывает).
Первый раз каждый блок рекламы один раз догружает год (DEEP_DAYS) — чтобы ДРР считался по всей истории заказов.
Сколько истории хранит Performance API, Озон не пишет: догрузка идёт от свежих дат к старым, и если Озон
отказывает за старый период, на этом останавливается (без ошибки) и больше не повторяется.
Асинхронные отчёты: не больше одного одновременно на аккаунт, до 10 кампаний и 62 дней в отчёте.
"""
import logging
import threading
from datetime import date, timedelta

from .. import config, db, perfreport
from ..http import ApiError
from . import register
from .util import chunks, dumps, step

log = logging.getLogger("ozondata.ads")

REPORT_DAYS = 62
REPORT_CAMPAIGNS = 10
DEEP_DAYS = 364


def _deep_path():
    import os
    return os.path.join(config.DATA_DIR, "ads_deep_load.json")


def deep_done(shop, name):
    return bool(config.read_json(_deep_path(), {}).get("%s:%s" % (shop, name)))


_deep_lock = threading.Lock()


def mark_deep(shop, name, note):
    # магазины и блоки собираются одновременно (1.19.0): без блокировки две отметки «прочитал — дописал — записал»
    # затирали друг друга, и год рекламы потом догружался заново
    with _deep_lock:
        d = config.read_json(_deep_path(), {})
        d["%s:%s" % (shop, name)] = note
        config.write_json(_deep_path(), d)


def period(ctx, name=None):
    """→ (с, по, обычное начало, догрузка года?)."""
    today = date.fromisoformat(ctx.date_msk)
    normal = (today - timedelta(days=int(ctx.settings["history_days"]))).isoformat()
    if ctx.extra.get("date_from"):
        return ctx.extra["date_from"], today.isoformat(), normal, False
    if name and not deep_done(ctx.code, name):
        d_from = (today - timedelta(days=DEEP_DAYS)).isoformat()
        ctx.extra["mart_from"] = min(d_from, ctx.extra.get("mart_from") or d_from)
        return d_from, today.isoformat(), normal, True
    return normal, today.isoformat(), normal, False


def each_window(ctx, name, fn, days=REPORT_DAYS):
    """fn(a, b) по окнам от свежих дат к старым. Окно целиком старше обычного периода, которое Озон не отдал, —
    конец истории: дальше не идём. Окно с днями обычного периода — ошибка как обычно."""
    d_from, d_to, normal, deep = period(ctx, name)
    stopped = None
    ws = list(reversed(list(windows(d_from, d_to, days))))
    for k, (a, b) in enumerate(ws):
        step(ctx, k, len(ws), "период %s…%s (окно %d из %d)" % (a, b, k + 1, len(ws)))
        try:
            fn(a, b)
        except ApiError as e:
            if b >= normal or e.no_access:
                raise
            stopped = a
            log.warning("%s %s: Озон не отдал рекламу за %s…%s (%s) — раньше не догружаю", ctx.code, name, a, b, e)
            break
    if deep:
        mark_deep(ctx.code, name, "до %s" % stopped if stopped else d_from)


def windows(d_from, d_to, days=REPORT_DAYS):
    a, end = date.fromisoformat(d_from), date.fromisoformat(d_to)
    while a <= end:
        b = min(end, a + timedelta(days=days - 1))
        yield a.isoformat(), b.isoformat()
        a = b + timedelta(days=1)


def _rub_micro(v):
    try:
        return round(int(v) / 1e6, 2) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def campaigns(ctx):
    lst, page = [], 1
    while True:
        r = ctx.perf.get("/api/client/campaign", {"page": page, "pageSize": 100})
        part = r.get("list") or []
        lst += part
        total = int(r.get("total") or 0)
        if len(part) < 100 or (total and len(lst) >= total):
            break
        page += 1
    return lst


def wait_report(ctx, uuid, timeout=1200):
    """Ждём готовности асинхронного отчёта и скачиваем его (байты)."""
    waited, i = 0, 0
    while True:
        st = ctx.perf.get("/api/client/statistics/" + uuid)
        state = st.get("state")
        if state == "OK":
            break
        if state == "ERROR":
            raise ApiError(0, "Озон не сформировал отчёт: %s" % (st.get("error") or "ошибка"), "/api/client/statistics")
        if waited >= timeout:
            raise ApiError(0, "отчёт %s не готов за %d с" % (uuid, timeout), "/api/client/statistics")
        pause = min(20, 3 + i)
        ctx.perf.sleep(pause)
        waited += pause
        i += 1
    return ctx.perf.get("/api/client/statistics/report", {"UUID": uuid}, raw_bytes=True)


# ---------------- кампании и расход по дням ----------------

def parse_campaigns(shop, date_msk, lst, *, control=False):
    out = []
    for c in lst:
        out.append({
            "shop": shop, "date_msk": date_msk, "campaign_id": str(c.get("id")), "title": c.get("title"),
            "adv_object_type": c.get("advObjectType"), "payment_type": c.get("paymentType"), "state": c.get("state"),
            "placement": c.get("placement") if isinstance(c.get("placement"), str) else dumps(c.get("placement")),
            "strategy": c.get("productAutopilotStrategy"),
            "budget": _rub_micro(c.get("budget")), "daily_budget": _rub_micro(c.get("dailyBudget")),
            "weekly_budget": _rub_micro(c.get("weeklyBudget")),
            "from_date": c.get("fromDate"), "to_date": c.get("toDate"),
            "is_autocreated": 1 if c.get("isAutocreated") else 0 if c.get("isAutocreated") is not None else None,
            "raw_json": None if control else dumps(c),
        })
    return out


def parse_campaign_days(shop, pairs, fields):
    out = {}
    for cid, row in pairs:
        v, _ = perfreport.normalize(row, perfreport.CAMPAIGN_DAY)
        cid = v.get("campaign_id") or cid
        if not cid or not v.get("date"):
            continue
        r = out.setdefault((cid, v["date"]), {"shop": shop, "date_msk": v["date"], "campaign_id": str(cid)})
        for f in fields:
            if v.get(f) is not None:
                r[f] = v[f]
    return list(out.values())


@register(name="ads_campaigns", title="Реклама: кампании и расход по дням", group="ads", kind="history",
          schedule="daily", needs="ads", api="performance", order=60,
          tables=["ad_campaigns", "hist_ad_campaign_day"])
def run_campaigns(ctx):
    lst = campaigns(ctx)
    n = db.upsert("ad_campaigns", parse_campaigns(ctx.code, ctx.date_msk, lst))
    cnt = [n]

    def one(a, b):
        r = ctx.perf.get("/api/client/statistics/daily/json", {"dateFrom": a, "dateTo": b})
        cnt[0] += db.upsert("hist_ad_campaign_day", parse_campaign_days(
            ctx.code, perfreport.iter_rows(r),
            ["title", "views", "clicks", "expense", "avg_bid", "orders", "orders_money"]))
        r = ctx.perf.get("/api/client/statistics/expense/json", {"dateFrom": a, "dateTo": b})
        cnt[0] += db.upsert("hist_ad_campaign_day", parse_campaign_days(
            ctx.code, perfreport.iter_rows(r), ["title", "expense_bonus", "expense_account"]))
    each_window(ctx, "ads_campaigns", one)
    return cnt[0]


@register(name="ads_today", title="Реклама: расход за сегодня и вчера (для уведомлений)", group="ads",
          kind="history", schedule="prices", needs="ads", api="performance", order=64,
          tables=["hist_ad_campaign_day", "snap_ad_spend"])
def run_today(ctx):
    """Каждые N часов (вместе со снимками цен): расход кампаний за вчера и сегодня «пока что» — чтобы
    уведомление о резком росте расхода (adalert) пришло в тот же день, а не утром после ежедневного сбора.
    Один быстрый запрос без очереди отчётов; ежедневный сбор потом перезапишет те же строки."""
    today = date.fromisoformat(ctx.date_msk)
    r = ctx.perf.get("/api/client/statistics/daily/json",
                     {"dateFrom": (today - timedelta(days=1)).isoformat(), "dateTo": today.isoformat()})
    rows = parse_campaign_days(ctx.code, perfreport.iter_rows(r), ["title", "views", "clicks", "expense", "avg_bid",
                                                                   "orders", "orders_money"])
    # ход дня: сколько потрачено к этому часу (для сравнения «к этому часу» с прошлыми днями)
    now = config.now_msk()
    snap = config.iso(config.now_utc())
    day, minute = now.date().isoformat(), now.hour * 60 + now.minute
    spend = [{"shop": ctx.code, "snapshot_at": snap, "date_msk": day, "minute": minute,
              "campaign_id": row["campaign_id"], "expense": row.get("expense") or 0}
             for row in rows if row["date_msk"] == day]
    with db.transaction(db.connect()):
        n = db.upsert("hist_ad_campaign_day", rows)
        n += db.upsert("snap_ad_spend", spend)
    return n


# ---------------- оплата за клик: товары по дням ----------------

def parse_sku_rows(shop, pairs, source, campaign=None):
    out = {}
    for cid, row in pairs:
        v, extra = perfreport.normalize(row, perfreport.SKU_DAY)
        cid = v.pop("campaign_id", None) or cid or campaign
        if not v.get("sku") or not v.get("date") or not cid:
            continue
        r = {"shop": shop, "date_msk": v.pop("date"), "campaign_id": str(cid), "source": source,
             "extra_json": dumps(extra)}
        r.update(v)
        out[(r["date_msk"], r["campaign_id"], r["sku"])] = r
    return list(out.values())


def _cpc_campaign_ids(ctx, d_from):
    """Кампании «оплата за клик», по которым был расход за период (экономим лимиты отчётов)."""
    # В ad_campaigns по снимку в день. Соединение по ID размножало расход на всю историю кампании.
    ids = [cid for cid, in db.tuples(
        """SELECT DISTINCT c.campaign_id FROM hist_ad_campaign_day c
           WHERE c.shop=? AND c.date_msk>=? AND COALESCE(c.expense,0)+COALESCE(c.views,0)>0
             AND c.campaign_id IN (SELECT campaign_id FROM ad_campaigns WHERE shop=? AND adv_object_type='SKU')
           ORDER BY c.campaign_id""", (ctx.code, d_from, ctx.code))]
    if ids:
        return ids
    return sorted({r["campaign_id"] for r in db.rows(
        """SELECT campaign_id FROM ad_campaigns WHERE shop=? AND adv_object_type='SKU'
           AND date_msk=(SELECT MAX(date_msk) FROM ad_campaigns WHERE shop=?)
           AND COALESCE(state,'') NOT IN ('CAMPAIGN_STATE_ARCHIVED')""", (ctx.code, ctx.code))})


@register(name="ads_cpc_sku", title="Реклама «оплата за клик» по товарам и дням", group="ads", kind="history",
          schedule="daily", needs="ads_cpc", api="performance", order=61, tables=["hist_ad_sku_day"])
def run_cpc_sku(ctx):
    d_from = period(ctx, "ads_cpc_sku")[0]
    ids = _cpc_campaign_ids(ctx, d_from)
    if not ids:
        return 0
    n = 0
    # 1) быстрый метод: только за вчера, зато без очереди отчётов и с готовым ДРР
    yday = (date.fromisoformat(ctx.date_msk) - timedelta(days=1)).isoformat()
    quick_err = None
    try:
        for part in chunks(ids, 100):
            r = ctx.perf.post("/api/client/statistics/products/sku",
                              {"campaignIds": part, "dateFrom": yday, "dateTo": yday})
            n += db.upsert("hist_ad_sku_day", parse_sku_rows(ctx.code, perfreport.iter_rows(r), "products_sku"))
    except ApiError as e:
        quick_err = e
        log.warning("%s: /statistics/products/sku: %s", ctx.code, e)
    # 2) асинхронный отчёт с группировкой по дням — за весь период
    cnt = [n]

    def one(a, b):
        for part in chunks(ids, REPORT_CAMPAIGNS):
            r = ctx.perf.post("/api/client/statistics/json",
                              {"campaigns": part, "dateFrom": a, "dateTo": b, "groupBy": "DATE"})
            data = wait_report(ctx, r["UUID"])
            pairs = perfreport.iter_report(data)
            cnt[0] += db.upsert("hist_ad_sku_day", parse_sku_rows(
                ctx.code, pairs, "report", campaign=part[0] if len(part) == 1 else None))
    each_window(ctx, "ads_cpc_sku", one)
    n = cnt[0]
    if quick_err and not n:
        raise quick_err
    return n


# ---------------- оплата за заказ: каждый заказ ----------------

def parse_cpo(shop, pairs, report):
    out = {}
    for _, row in pairs:
        v, extra = perfreport.normalize(row, perfreport.CPO_ORDER)
        if not v.get("sku") and not v.get("adv_sku"):
            continue
        key = v.get("order_id") or v.get("order_number")
        if not key:
            key = "%s|%s|%s" % (v.get("date"), v.get("sku"), v.get("price"))
        r = {"shop": shop, "report": report, "order_key": str(key), "date_msk": v.pop("date", None),
             "extra_json": dumps(extra)}
        r.update(v)
        r["sku"] = r.get("sku") or r.get("adv_sku")
        out[(r["order_key"], r["sku"])] = r
    return list(out.values())


def fix_cpo_rows():
    """До 1.23.1 в JSON-отчёте «все товары» не узнавались adv_money_spent (расход), abs_bid (ставка, ₽) и
    vendor_code (артикул) — они лежат в extra_json, а bid (ставка в %) записан как ставка в ₽. Расход «оплата за
    заказ» из-за этого был 0. Перекладываем уже собранные строки (один раз: у исправленных расход заполнен)."""
    import json
    fixed = []
    for r in db.rows("""SELECT * FROM hist_ad_cpo_order WHERE expense IS NULL
                        AND (extra_json LIKE '%adv_money_spent%' OR extra_json LIKE '%abs_bid%')"""):
        try:
            extra = json.loads(r.get("extra_json") or "{}")
        except ValueError:
            continue
        if not isinstance(extra, dict):
            continue
        r["expense"] = perfreport.ru_num(extra.pop("adv_money_spent", None))
        if "abs_bid" in extra:
            if r.get("bid_percent") is None:
                r["bid_percent"] = r.get("bid_rub")
            r["bid_rub"] = perfreport.ru_num(extra.pop("abs_bid"))
        if extra.get("vendor_code") and not r.get("offer_id"):
            r["offer_id"] = str(extra.pop("vendor_code")).strip()
        r["extra_json"] = dumps(extra)
        fixed.append(r)
    if fixed:
        db.upsert("hist_ad_cpo_order", fixed)
        log.info("Оплата за заказ: исправлено строк — %d", len(fixed))
    return len(fixed)


@register(name="ads_cpo", title="Реклама «оплата за заказ» по заказам", group="ads", kind="history",
          schedule="daily", needs="ads_cpo", api="performance", order=62, tables=["hist_ad_cpo_order"])
def run_cpo(ctx):
    st = {"n": 0, "ok": 0}
    errors = []

    def one(a, b):
        t_from, t_to = a + "T00:00:00+03:00", b + "T23:59:59+03:00"
        win_ok, win_err = 0, None
        for report, call in (
            ("selected", lambda: ctx.perf.post("/api/client/statistic/orders/generate/json",
                                               {"from": t_from, "to": t_to})),
            ("all_sku", lambda: ctx.perf.get("/api/client/statistics/all_sku_promo/orders/generate/json",
                                             {"timeBounds.from": t_from, "timeBounds.to": t_to})),
        ):
            try:
                r = call()
                data = wait_report(ctx, r["UUID"])
                st["n"] += db.upsert("hist_ad_cpo_order", parse_cpo(ctx.code, perfreport.iter_report(data), report))
                st["ok"] += 1
                win_ok += 1
            except ApiError as e:
                errors.append("%s: %s" % (report, e))
                win_err = e
                log.warning("%s: оплата за заказ (%s): %s", ctx.code, report, e)
        if not win_ok and win_err is not None:
            raise win_err           # за окно ничего не отдал — для старого окна это конец истории
    try:
        each_window(ctx, "ads_cpo", one)
    except ApiError:
        if not st["ok"]:
            raise ApiError(0, "; ".join(errors)[:900], "ads_cpo")
    return st["n"]


# ---------------- ставки по товарам (снимок раз в день) — для журнала событий ----------------

def _f(v):
    try:
        return float(str(v).replace(",", ".")) if v not in (None, "") else None
    except ValueError:
        return None


def parse_cpc_bids(shop, date_msk, snapshot_at, campaign_id, products):
    out = []
    for p in products or []:
        sku = p.get("sku")
        try:
            sku = int(sku)
        except (TypeError, ValueError):
            continue
        bid = _f(p.get("bid"))
        out.append({"shop": shop, "date_msk": date_msk, "snapshot_at": snapshot_at, "campaign_id": str(campaign_id),
                    "sku": sku, "payment": "CPC", "bid": round(bid / 1e6, 2) if bid and bid > 1000 else bid,
                    "target_cir": _f(p.get("targetCir")), "top_position": p.get("topPosition")})
    return out


def promo_flag(value):
    if value is None:
        return None
    return {"1": 1, "0": 0, "true": 1, "false": 0}.get(str(value).strip().lower())


def parse_cpo_bids(shop, date_msk, snapshot_at, products):
    out = []
    for p in products or []:
        try:
            sku = int(p.get("sku"))
        except (TypeError, ValueError):
            continue
        prev = p.get("previousBid") or {}
        out.append({"shop": shop, "date_msk": date_msk, "snapshot_at": snapshot_at, "campaign_id": "search_promo",
                    "sku": sku, "payment": "CPO", "bid": _f(p.get("bid")), "bid_rub": _f(p.get("bidPrice")),
                    "enabled": promo_flag(p.get("searchPromoStatus")), "visibility_index": p.get("visibilityIndex"),
                    "bid_changed_at": prev.get("updatedAt")})
    return out


@register(name="ads_bids", title="Реклама: ставки по товарам", group="ads", kind="snapshot",
          schedule="daily", needs="ads", api="performance", order=63, tables=["snap_ad_bid"])
def run_bids(ctx):
    """CPC — по каждой работающей кампании «оплата за клик», CPO — общий список «оплаты за заказ».
    Ставки в Озоне меняют без истории: по ежедневным снимкам журнал событий видит, когда ставка поменялась."""
    snap = config.iso(config.now_utc())
    ids = [cid for cid, in db.tuples(
        """SELECT campaign_id FROM ad_campaigns WHERE shop=? AND date_msk=? AND adv_object_type='SKU'
           AND state='CAMPAIGN_STATE_RUNNING'""", (ctx.code, ctx.date_msk))]
    # У небольших кампаний одна-две ставки. Не открываем транзакцию на каждую кампанию.
    batch = []

    def save(rows):
        if rows and batch and (batch[0]["payment"] != rows[0]["payment"] or len(batch) >= 500):
            db.upsert("snap_ad_bid", batch)
            batch.clear()
        batch.extend(rows)
        return len(rows)

    n = read_bids(ctx, ids, snap, save)
    db.upsert("snap_ad_bid", batch)
    return n


@register(name="ad_control", title="Реклама: история настроек вместе с ценами", group="ads",
          kind="snapshot", schedule="prices", needs="ads", api="performance", order=64,
          tables=["snap_ad_control"])
def run_control(ctx):
    """Читаем настройки, не заказывая повторно расходные отчёты.
    Один полный снимок на слот. Не принимаем частичный ответ за отключение рекламы.
    """
    saved = db.rows("SELECT COUNT(*) AS n FROM snap_ad_control WHERE shop=? AND slot=?",
                    (ctx.code, ctx.slot))[0]["n"]
    if saved:
        return saved  # повтор после успешного слота не смешивает два состава кампании
    snap = config.iso(config.now_utc())
    rows = parse_campaigns(ctx.code, ctx.date_msk, campaigns(ctx), control=True)
    ids = [r["campaign_id"] for r in rows if r["adv_object_type"] == "SKU"
           and r["state"] == "CAMPAIGN_STATE_RUNNING"]
    for r in rows:
        r.update(sku=0, payment=r["payment_type"])

    def append(batch):
        rows.extend(batch)
        return len(batch)

    read_bids(ctx, ids, snap, append, strict=True)
    for r in rows:
        r.update(slot=ctx.slot, snapshot_at=snap)
    return db.upsert("snap_ad_control", rows)


def read_bids(ctx, ids, snap, save, strict=False):
    n, errors = 0, []
    for cid in ids:
        page = 1
        try:
            while True:
                r = ctx.perf.get("/api/client/campaign/%s/v2/products" % cid, {"page": page, "pageSize": 100})
                part = r.get("products") or []
                n += save(parse_cpc_bids(ctx.code, ctx.date_msk, snap, cid, part))
                if len(part) < 100:
                    break
                page += 1
        except ApiError as e:
            errors.append("%s: %s" % (cid, e))
            log.warning("%s: ставки кампании %s: %s", ctx.code, cid, e)
    if (ctx.shop.get("caps") or {}).get("ads_cpo"):
        page = 1
        try:
            while True:
                r = ctx.perf.post("/api/client/campaign/search_promo/v2/products", {"page": page, "pageSize": 100})
                part = r.get("products") or []
                n += save(parse_cpo_bids(ctx.code, ctx.date_msk, snap, part))
                if len(part) < 100:
                    break
                page += 1
        except ApiError as e:
            errors.append("оплата за заказ: %s" % e)
            log.warning("%s: ставки «оплата за заказ»: %s", ctx.code, e)
    if errors and (strict or not n):
        raise ApiError(0, "; ".join(errors)[:900], "ads_bids")
    return n
