"""rFBS программа не учитывает: ни заказы rFBS, ни товары, которые продаются только по rFBS.

Товар «только rFBS» (dim_product.rfbs_only = 1) — у него есть признак rFBS (остаток на складе rFBS по
/v3/product/info/list, заказы rFBS в старых данных или он уже был отмечен раньше) и нет ни одного признака
продаж через Озон: остатка FBO/FBS сейчас, остатков FBO в снимках, заказов FBO/FBS. Такие товары не
запрашиваются у Озона (цена покупателя, остатки, контент-рейтинг…), не попадают в таблицы снимков и истории,
в витрину, группы SKU и «Аналитику». Появился остаток FBO или заказ FBO/FBS — отметка снимается сама при
следующем сборе «Товары».
"""
import logging

from . import db

log = logging.getLogger("ozondata.rfbs")


def refresh(shop):
    """Пересчитать rfbs_only по уже записанным остаткам и заказам. Возвращает число товаров «только rFBS»."""
    prods = db.rows("""SELECT product_id, sku, stock_fbo, stock_fbs, stock_rfbs, rfbs_only FROM dim_product
                       WHERE shop=?""", (shop,))
    if not prods:
        return 0
    skus_of = {}
    for r in db.rows("SELECT product_id, sku FROM dim_sku WHERE shop=?", (shop,)):
        skus_of.setdefault(r["product_id"], set()).add(r["sku"])
    rfbs_sold = {r["sku"] for r in db.rows("""SELECT DISTINCT sku FROM hist_posting_item
                                              WHERE shop=? AND scheme='rFBS'""", (shop,))}

    def has_history(sku):
        # История нужна только кандидатам на исключение. Останавливаемся на первом доказательстве.
        return db.connect().execute("""SELECT 1 FROM hist_posting_item WHERE shop=? AND sku=?
                                      AND scheme IN ('FBO','FBS')
                                      UNION ALL SELECT 1 FROM snap_stock_cluster WHERE shop=? AND sku=?
                                      AND COALESCE(available,0)+COALESCE(valid,0)+COALESCE(transit,0)
                                          +COALESCE(requested,0)>0 LIMIT 1""",
                                    (shop, sku, shop, sku)).fetchone() is not None
    out, n = [], 0
    for p in prods:
        skus = set(skus_of.get(p["product_id"], set())) | ({p["sku"]} if p["sku"] else set())
        signal = (p["stock_rfbs"] or 0) > 0 or p["rfbs_only"] == 1 or bool(skus & rfbs_sold)
        on_ozon = (p["stock_fbo"] or 0) > 0 or (p["stock_fbs"] or 0) > 0
        flag = int(signal and not on_ozon and not any(has_history(s) for s in skus))
        n += flag
        if flag != p["rfbs_only"]:
            out.append({"shop": shop, "product_id": p["product_id"], "rfbs_only": flag})
    if out:
        db.upsert("dim_product", out)
    if n:
        log.info("%s: товаров только по rFBS — %d, программа их не собирает", shop, n)
    return n


def skus(shop):
    """SKU товаров «только rFBS»."""
    return {r["sku"] for r in db.rows(
        """SELECT s.sku FROM dim_sku s JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id
           WHERE s.shop=? AND p.rfbs_only=1
           UNION SELECT sku FROM dim_product WHERE shop=? AND rfbs_only=1 AND sku IS NOT NULL""", (shop, shop))}


def product_ids(shop):
    return {r["product_id"] for r in db.rows("SELECT product_id FROM dim_product WHERE shop=? AND rfbs_only=1",
                                             (shop,))}


def keep(shop, rows, field="sku", excluded=None):
    """Строки без товаров «только rFBS» (по полю field: sku или product_id)."""
    if excluded is None:
        excluded = product_ids(shop) if field == "product_id" else skus(shop)
    if not excluded:
        return rows
    return [r for r in rows if r.get(field) not in excluded]


def keep_accruals(shop, rows, excluded=None):
    """Начисления (строки hist_accrual) без rFBS: продажи по схеме rFBS и товары «только rFBS».

    Начисление убирается целиком, вместе с итогом (line=total): итог — строка без SKU, и без этого деньги за такой
    товар оставались в прибыли магазина «прочими услугами», без себестоимости и налога. Если в начислении есть и
    другие товары, из итога вычитается только часть исключённых."""
    if excluded is None:
        excluded = skus(shop)
    by = {}
    for r in rows:
        by.setdefault(r["accrual_id"], []).append(r)
    out = []
    for lines in by.values():
        own = {r["sku"] for r in lines if r["sku"] is not None}
        if any("RFBS" in (r["delivery_schema"] or "").upper() for r in lines) or (own and own <= excluded):
            continue
        if own & excluded:
            from . import finance
            minus = sum(a for s, _, a in finance.decompose(lines, {})[0] if s in excluded)
            lines = [dict(r, amount=round(r["amount"] - minus, 2)) if r["line"] == "total" else r
                     for r in lines if r["sku"] not in excluded]
        out += lines
    return out


RELOAD = "reload"        # fin_days.revision: день надо загрузить у Озона заново


def recheck_accruals(shop):
    """Дни, где до 2.17.2 остались деньги rFBS, загрузить заново при следующем сборе финансов. → сколько дней.

    У товаров «только rFBS» строки удалялись, а итог начисления оставался — теперь это начисление по отправлению или
    товару из одного итога. Чьё оно, по базе уже не узнать, поэтому день запрашивается у Озона ещё раз."""
    days = [r["d"] for r in db.rows(
        """SELECT DISTINCT t.date_msk d FROM hist_accrual t WHERE t.shop=? AND t.line='total' AND (
             UPPER(COALESCE(t.delivery_schema,'')) LIKE '%RFBS%' OR (t.category IN ('POSTING','ITEM') AND NOT EXISTS (
               SELECT 1 FROM hist_accrual x WHERE x.shop=t.shop AND x.accrual_id=t.accrual_id AND x.line<>'total')))""",
        (shop,))]
    if days:
        c = db.connect()
        with db.transaction(c):
            c.executemany("UPDATE fin_days SET revision=? WHERE shop=? AND date_msk=?",
                          [(RELOAD, shop, d) for d in days])
        log.info("%s: начисления за %d дн. загрузятся заново — без rFBS", shop, len(days))
    return len(days)


def _purge_accruals(shop, ex):
    """Товар стал «только rFBS»: его начисления убрать вместе с деньгами в итоге. → сколько строк убрано."""
    c, n = db.connect(), 0
    for i in range(0, len(ex), 500):
        part = ex[i:i + 500]
        ids = [r["accrual_id"] for r in db.rows("SELECT DISTINCT accrual_id FROM hist_accrual WHERE shop=? AND sku IN (%s)"
                                                % ",".join("?" * len(part)), [shop] + part)]
        for k in range(0, len(ids), 500):
            some = ids[k:k + 500]
            where = "shop=? AND accrual_id IN (%s)" % ",".join("?" * len(some))
            rows = db.rows("SELECT * FROM hist_accrual WHERE " + where, [shop] + some)
            kept = keep_accruals(shop, rows, set(ex))
            with db.transaction(c):
                c.execute("DELETE FROM hist_accrual WHERE " + where, [shop] + some)
                db.upsert("hist_accrual", kept, c)
                c.executemany("UPDATE fin_days SET revision=lower(hex(randomblob(16))) WHERE shop=? AND date_msk=?",
                              [(shop, d) for d in {r["date_msk"] for r in rows}])
            n += len(rows) - len(kept)
    return n


def active_skus(shop, sql="SELECT DISTINCT sku FROM dim_sku WHERE shop=?"):
    """SKU магазина для запросов к Озону — без товаров «только rFBS»."""
    ex = skus(shop)
    return [r["sku"] for r in db.rows(sql, (shop,)) if r["sku"] not in ex]


LIVE_DAYS = 30           # товар с заказом FBO/FBS или с остатком за столько дней запрашивается, даже если он в архиве


def live_skus(shop, today):
    """active_skus без карточек старых партий: остаются товары из последнего списка магазина (Озон отдаёт в нём всё,
    кроме архива), товары с остатком по карточке и те, что продавались или лежали на складах за LIVE_DAYS дней."""
    from datetime import date, timedelta
    since = (date.fromisoformat(today) - timedelta(days=LIVE_DAYS)).isoformat()
    last = db.rows("SELECT MAX(started_at) t FROM run_methods WHERE shop=? AND collector='products' AND status='ok'",
                   (shop,))[0]["t"]
    live = {r["sku"] for r in db.rows(
        """SELECT s.sku FROM dim_sku s LEFT JOIN dim_product p ON p.shop=s.shop AND p.product_id=s.product_id
           WHERE s.shop=? AND (p.product_id IS NULL OR COALESCE(p.stock_fbo,0)+COALESCE(p.stock_fbs,0)>0
                               OR (COALESCE(p.is_archived,0)=0 AND COALESCE(p.collected_at,'')>=?))""",
        (shop, last or ""))}
    live |= {r["sku"] for r in db.rows("""SELECT DISTINCT sku FROM hist_posting_item WHERE shop=? AND date_msk>=?
                                          AND scheme IN ('FBO','FBS')""", (shop, since))}
    live |= {r["sku"] for r in db.rows("""SELECT DISTINCT sku FROM snap_stock_cluster WHERE shop=? AND date_msk>=? AND
                                          COALESCE(available,0)+COALESCE(valid,0)+COALESCE(transit,0)
                                          +COALESCE(requested,0)>0""", (shop, since))}
    return [s for s in active_skus(shop) if s in live]


# таблицы, из которых убираются строки товаров «только rFBS» (справочники товаров остаются — в них отметка;
# себестоимость и ручные события — ввод пользователя, их не трогаем)
PURGE_KEEP = {"dim_product", "dim_sku", "dim_cost", "dim_cost_supply"}


def purge(shop, tables=None):
    """Убрать уже собранное по rFBS: отправления и возвраты rFBS, все строки товаров «только rFBS».

    Вызывается в конце каждого сбора (до пересчёта витрины). Возвращает число удалённых строк.
    """
    c = db.connect()
    n = 0

    def run(sql, args):
        nonlocal n
        with db.transaction(c):
            n += c.execute(sql, args).rowcount
    if tables is None:
        run("DELETE FROM hist_posting_item WHERE shop=? AND scheme='rFBS'", (shop,))
        run("DELETE FROM hist_posting WHERE shop=? AND scheme='rFBS'", (shop,))
    if tables is None or "hist_return" in tables:
        run("DELETE FROM hist_return WHERE shop=? AND UPPER(COALESCE(schema,''))='RFBS'", (shop,))
    ex, pids = sorted(skus(shop)), sorted(product_ids(shop))
    if ex or pids:
        for t in db.TABLES:
            if tables is not None and t["name"] not in tables:
                continue
            cols = [x[0] for x in t["columns"]]
            if t["name"] in PURGE_KEEP or "shop" not in cols:
                continue
            if t["name"] == "hist_accrual":
                n += _purge_accruals(shop, ex)
                continue
            extra = " AND source='auto'" if t["name"] == "events" else ""
            for field, ids in (("sku", ex), ("product_id", pids)):
                if field not in cols or not ids:
                    continue
                for i in range(0, len(ids), 500):
                    part = ids[i:i + 500]
                    run("DELETE FROM %s WHERE shop=? AND %s IN (%s)%s"
                        % (t["name"], field, ",".join("?" * len(part)), extra), [shop] + part)
    if n:
        log.info("%s: убрано строк rFBS и товаров «только rFBS» — %d", shop, n)
    return n
