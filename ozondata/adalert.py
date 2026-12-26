"""Уведомления о резком росте расхода на рекламу (1.11.0).

Расход за день сравнивается с «обычным днём» — медианой предыдущих ads_alert_days дней (по Москве).
Уведомление, если расход ≥ ads_alert_factor × обычный и больше обычного хотя бы на ads_alert_min_rub ₽.
Считается по магазину целиком и по группам SKU (кампания «оплата за клик», все товары которой в одной группе,
относится к этой группе; кампания со смешанными товарами или «оплата за заказ» — отдельной строкой по названию).
Сегодняшний день (с 1.14.0) — «к этому часу»: расход к часу последнего снимка (сбор ads_today каждые N часов
пишет snap_ad_spend) против расхода прошлых дней к тому же часу (их снимки, между снимками — по прямой, итог дня —
точка 24:00). Пока прошлых дней со снимками меньше трёх — сравнение с целым обычным днём, как в 1.13.0.

Источник — hist_ad_campaign_day (Performance /statistics/daily/json). Уведомления — таблица ads_alert;
действующие (сегодня и вчера, не скрытые) выгружаются в DATA_DIR/alerts.json — его читают соседние программы
(«Поставки», «Аналитика», «Характеристики»), папка данных у них подключена только для чтения.
«Понятно» в любой программе → POST /api/alerts/dismiss сюда (из браузера, адрес — ui_url в alerts.json).
"""
import logging
import os
from datetime import date, timedelta

from . import config, db

log = logging.getLogger("ozondata.adalert")

ALERTS_FILE = "alerts.json"
UI_URL_FILE = "ui_url.txt"
SHOW_DAYS = 2          # показываем уведомления за сегодня и вчера
MIN_BASE_DAYS = 3      # обычный день — хотя бы по 3 дням с расходом (новая партия не шумит)


def _median(v):
    v = sorted(v)
    n = len(v)
    if not n:
        return None
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def _campaign_groups(shop, since):
    """campaign_id → (group_key, group_name), если все товары кампании в одной группе."""
    skus = {}
    for r in db.rows("""SELECT DISTINCT campaign_id, sku FROM snap_ad_bid WHERE shop=? AND date_msk>=?
                        UNION SELECT DISTINCT campaign_id, sku FROM hist_ad_sku_day WHERE shop=? AND date_msk>=?""",
                     (shop, since, shop, since)):
        skus.setdefault(str(r["campaign_id"]), set()).add(r["sku"])
    grp = {r["sku"]: (r["group_key"], r["group_name"] or r["group_key"]) for r in db.rows(
        "SELECT sku, group_key, group_name FROM sku_groups WHERE shop=? AND group_key IS NOT NULL", (shop,))}
    out = {}
    for cid, ss in skus.items():
        gs = {grp[s] for s in ss if s in grp}
        if len(gs) == 1:
            out[cid] = gs.pop()
    return out


def series(shop, d_from, d_to):
    """{subject_key: {"kind", "title", "days": {date: ₽}}} — магазин, группы и прочие кампании."""
    rows = db.rows("""SELECT date_msk, campaign_id, MAX(title) title, SUM(COALESCE(expense,0)) e
                      FROM hist_ad_campaign_day WHERE shop=? AND date_msk BETWEEN ? AND ?
                      GROUP BY date_msk, campaign_id""", (shop, d_from, d_to))
    titles = {r["campaign_id"]: r["title"] for r in db.rows(
        """SELECT campaign_id, title, MAX(date_msk) d FROM ad_campaigns WHERE shop=? AND title IS NOT NULL
           GROUP BY campaign_id""", (shop,))}
    cg = _campaign_groups(shop, (date.fromisoformat(d_to) - timedelta(days=30)).isoformat())
    out = {"shop": {"kind": "shop", "title": "весь магазин", "days": {}, "snaps": {}}}

    def subject(cid, title=None):
        if cid in cg:
            key, title, kind = "g:" + cg[cid][0], cg[cid][1], "group"
        else:
            key, kind = "c:" + cid, "campaign"
            title = "кампания «%s»" % (titles.get(cid) or title or cid)
        return out.setdefault(key, {"kind": kind, "title": title, "days": {}, "snaps": {}})

    for r in rows:
        d, cid, e = r["date_msk"], str(r["campaign_id"]), r["e"] or 0
        out["shop"]["days"][d] = out["shop"]["days"].get(d, 0) + e
        s = subject(cid, r["title"])
        s["days"][d] = s["days"].get(d, 0) + e
    # ход дня по снимкам: snaps[день][(минута, снимок)] = ₽ с начала дня; снимок есть у магазина — у остальных 0
    taken = {}
    for r in db.rows("""SELECT date_msk, snapshot_at, MAX(minute) m, campaign_id, SUM(COALESCE(expense,0)) e
                        FROM snap_ad_spend WHERE shop=? AND date_msk BETWEEN ? AND ?
                        GROUP BY date_msk, snapshot_at, campaign_id""", (shop, d_from, d_to)):
        k = (r["m"], r["snapshot_at"])
        taken.setdefault(r["date_msk"], set()).add(k)
        for s in (out["shop"], subject(str(r["campaign_id"]))):
            day = s["snaps"].setdefault(r["date_msk"], {})
            day[k] = day.get(k, 0) + (r["e"] or 0)
    for s in out.values():
        for d, ks in taken.items():
            day = s["snaps"].setdefault(d, {})
            for k in ks:
                day.setdefault(k, 0)
    return out


MAX_GAP_MIN = 240      # к этому часу — только если соседние снимки дня не дальше 4 ч друг от друга


def spent_by(s, day, minute, full_day):
    """Сколько subject потратил в day к minute (по снимкам, между ними — по прямой). full_day — день закончился
    и его итог (hist_ad_campaign_day) — точка 24:00. Нет снимков рядом — None."""
    pts = [(0, 0.0)] + sorted((m, v) for (m, _), v in (s["snaps"].get(day) or {}).items())
    if full_day:
        pts.append((1440, s["days"].get(day, 0)))
    lo = max((p for p in pts if p[0] <= minute), default=None)
    hi = min((p for p in pts if p[0] >= minute), default=None)
    if lo is None or hi is None or hi[0] - lo[0] > MAX_GAP_MIN:
        return None
    if hi[0] == lo[0]:
        return hi[1]
    return lo[1] + (hi[1] - lo[1]) * (minute - lo[0]) / (hi[0] - lo[0])


def judge_hour(s, day, minute, value, cfg, all_days, skip=()):
    """Сегодня к minute: value против расхода прошлых дней к тому же часу. → (обычно, раз) / None;
    False — прошлых дней со снимками к этому часу мало (тогда сравнение с целым днём)."""
    n = int(cfg["ads_alert_days"])
    prev = [d for d in all_days if d < day and d not in skip][-n:]
    base_v = [v for v in (spent_by(s, d, minute, True) for d in prev) if v is not None]
    if sum(1 for v in base_v if v > 0) < MIN_BASE_DAYS:
        return False
    base = _median(base_v)
    if base <= 0 or value < float(cfg["ads_alert_factor"]) * base or value - base < float(cfg["ads_alert_min_rub"]):
        return None
    return round(base, 2), round(value / base, 2)


def judge(days, day, cfg, all_days, skip=()):
    """→ (обычный день, во сколько раз) если день — резкий рост, иначе None.
    all_days — дни, за которые у магазина вообще есть данные рекламы (нет строки кампании = 0 ₽);
    skip — прошлые дни-скачки: в обычный день не входят (второй день скачка сравнивается с обычным, не с первым)."""
    n = int(cfg["ads_alert_days"])
    prev = [d for d in all_days if d < day and d not in skip][-n:]
    base_v = [days.get(d, 0) for d in prev]
    if sum(1 for v in base_v if v > 0) < MIN_BASE_DAYS:
        return None
    base = _median(base_v)
    v = days.get(day, 0)
    if base <= 0 or v < float(cfg["ads_alert_factor"]) * base or v - base < float(cfg["ads_alert_min_rub"]):
        return None
    return round(base, 2), round(v / base, 2)


def rebuild(shop, today=None):
    """Найти скачки за последние SHOW_DAYS дней и записать в ads_alert; обновить alerts.json."""
    cfg = config.settings()
    if not cfg.get("ads_alert_on", True):
        export()
        return 0
    today = today or config.now_msk().date().isoformat()
    t = date.fromisoformat(today)
    d_from = (t - timedelta(days=int(cfg["ads_alert_days"]) + 2 * SHOW_DAYS + 1)).isoformat()
    ser = series(shop, d_from, today)
    all_days = sorted(ser["shop"]["days"])
    now = config.iso(config.now_utc())
    show = {(t - timedelta(days=i)).isoformat() for i in range(SHOW_DAYS)}
    found = []
    for key, s in ser.items():
        spikes = set()
        for day in sorted(show):
            if day not in ser["shop"]["days"]:
                continue
            value, minute, j = s["days"].get(day, 0), None, False
            last = max((ser["shop"]["snaps"].get(day) or {}), default=None)
            if day == today and last:
                # сегодня — к часу последнего снимка против прошлых дней к тому же часу
                minute = last[0]
                value = s["snaps"][day].get(last, 0)
                j = judge_hour(s, day, minute, value, cfg, all_days, spikes)
            if j is False:          # снимков прошлых дней ещё мало — как раньше, с целым обычным днём
                minute, value = None, s["days"].get(day, 0)
                j = judge(s["days"], day, cfg, all_days, spikes)
            if not j:
                continue
            spikes.add(day)
            found.append({"shop": shop, "date_msk": day, "subject": key, "kind": s["kind"], "title": s["title"],
                          "expense": round(value, 2), "baseline": j[0], "ratio": j[1], "at_minute": minute,
                          "partial": 1 if day == today else 0, "updated_at": now})
    # одна группа и есть почти весь расход магазина — строка «весь магазин» повторяла бы её
    big = {r["date_msk"] for r in found if r["kind"] != "shop"
           and r["expense"] >= 0.8 * _shop_value(ser["shop"], r)}
    found = [r for r in found if not (r["kind"] == "shop" and r["date_msk"] in big)]
    if found:
        db.upsert("ads_alert", found)
    # день закончился ниже порога (утром за вчера Озон досчитал меньше) или строку перекрыла группа — убрать
    keep = {(r["date_msk"], r["subject"]) for r in found}
    for r in db.rows("SELECT date_msk, subject FROM ads_alert WHERE shop=? AND date_msk>=? AND dismissed_at IS NULL",
                     (shop, (t - timedelta(days=SHOW_DAYS - 1)).isoformat())):
        if (r["date_msk"], r["subject"]) not in keep:
            db.connect().execute("DELETE FROM ads_alert WHERE shop=? AND date_msk=? AND subject=?",
                                 (shop, r["date_msk"], r["subject"]))
    export()
    return len(found)


def _shop_value(shop_s, r):
    if r.get("at_minute") is None:
        return shop_s["days"].get(r["date_msk"], 0)
    return max((v for (m, _), v in (shop_s["snaps"].get(r["date_msk"]) or {}).items() if m == r["at_minute"]),
               default=0)


def ui_url():
    try:
        with open(os.path.join(config.DATA_DIR, UI_URL_FILE), encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def remember_ui(url):
    """Адрес, по которому открывают «Статистику» (из браузера) — соседи шлют сюда «Понятно»."""
    url = str(url or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")) or len(url) > 200 or url == ui_url():
        return
    with open(os.path.join(config.DATA_DIR, UI_URL_FILE), "w", encoding="utf-8") as f:
        f.write(url)
    export()


def active(today=None):
    from . import shops
    today = today or config.now_msk().date().isoformat()
    since = (date.fromisoformat(today) - timedelta(days=SHOW_DAYS - 1)).isoformat()
    out = []
    for r in db.rows("""SELECT * FROM ads_alert WHERE date_msk>=? AND dismissed_at IS NULL
                        ORDER BY date_msk DESC, kind='shop' DESC, ratio DESC""", (since,)):
        out.append({"id": "%s|%s|%s" % (r["shop"], r["date_msk"], r["subject"]), "shop": r["shop"],
                    "shop_name": shops.label(r["shop"]), "date": r["date_msk"], "kind": r["kind"],
                    "title": r["title"], "expense": r["expense"], "baseline": r["baseline"], "ratio": r["ratio"],
                    "partial": bool(r["partial"]), "text": text(r, shops.label(r["shop"]), today)})
    return out


def _rub(v):
    v = float(v or 0)
    return ("%.0f тыс. ₽" % (v / 1000)) if v >= 10000 else ("%.0f ₽" % v)


def text(r, shop_name, today):
    d = r["date_msk"]
    who = shop_name if r["kind"] == "shop" else "%s, %s" % (shop_name, r["title"])
    x = ("%.1f" % r["ratio"]).replace(".", ",")
    m = r["at_minute"] if "at_minute" in r.keys() else None
    if m is not None:
        hhmm = "%02d:%02d" % (m // 60, m % 60)
        when = "сегодня к %s" % hhmm if d == today else "%s.%s к %s" % (d[8:10], d[5:7], hhmm)
        return "Реклама %s: %s %s, обычно к этому часу %s (×%s)" % (who, _rub(r["expense"]), when,
                                                                   _rub(r["baseline"]), x)
    when = "сегодня (пока что)" if d == today and r["partial"] else "%s.%s" % (d[8:10], d[5:7])
    return "Реклама %s: %s за %s, обычно %s в день (×%s)" % (who, _rub(r["expense"]), when, _rub(r["baseline"]), x)


def export():
    """alerts.json для соседних программ (атомарная запись)."""
    try:
        data = {"updated_at": config.iso(config.now_utc()), "ui_url": ui_url(), "alerts": active()}
        config.write_json(os.path.join(config.DATA_DIR, ALERTS_FILE), data)
        return data
    except Exception:
        log.exception("alerts.json не записан")
        return None


def dismiss(b):
    """«Понятно»: {"ids": ["shop|date|subject", …]} или {"all": true}."""
    now = config.iso(config.now_utc())
    c = db.connect()
    if b.get("all"):
        ids = [a["id"] for a in active()]
    else:
        ids = [str(x) for x in (b.get("ids") or ([b["id"]] if b.get("id") else []))]
    n = 0
    for i in ids:
        p = i.split("|", 2)
        if len(p) != 3:
            continue
        cur = c.execute("UPDATE ads_alert SET dismissed_at=? WHERE shop=? AND date_msk=? AND subject=? "
                        "AND dismissed_at IS NULL", (now, p[0], p[1], p[2]))
        n += cur.rowcount
    export()
    return {"dismissed": n, "alerts": active()}
