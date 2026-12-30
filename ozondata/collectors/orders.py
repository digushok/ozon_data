"""Заказы по схемам торговли (FBO / FBS) — как отчёт заказов в личном кабинете. rFBS не собирается.

hist_posting — отправление: способ оплаты (в т.ч. карта Ozon Банка), Premium, юрлицо, доставка, город,
               кластеры, склад, отмена и кто отменил;
hist_posting_item — товары отправления: цена, зачёркнутая цена, скидка, комиссия, выплата, акции.

Собираются только схемы, выбранные в «Настройках» (по умолчанию — только FBO).
Первый сбор по схеме — за последний год (Озон отдаёт не больше года за запрос),
дальше каждый день — последние 30 дней (или history_days, если больше): за это время
обновляются статусы, отмены и выплаты.
По этой таблице «Аналитика» показывает только товары, которые хоть раз продавались по выбранным схемам.
"""
import logging
import re
from datetime import date, timedelta

from .. import config, db
from ..perfreport import ru_date
from . import register
from .util import ahead, dirty, dumps, flag, intv, mart_from, money, num, step

log = logging.getLogger("ozondata.orders")

SCHEMES = ("FBO", "FBS")      # rFBS программа не учитывает: такие отправления не сохраняются
PAGE = 100
REFETCH_DAYS = 30
SHORT_DAYS = 7         # ежечасный сбор: сегодня и 7 дней назад (решение владельца 30.12.2026), все 30 — раз в сутки
WIDE_EVERY_H = 26      # столько часов не было сбора за 30 дней (утренний не прошёл) — его сделает ежечасный
WITH = {"analytics_data": True, "financial_data": True}
PIECE_DAYS = 8         # период делится на куски, которые загружаются одновременно; год — кусками подлиннее
# от чего зависит витрина (mart.py): изменилось — пересчитать день заказа
ITEM_COLS = ("date_msk", "scheme", "status", "quantity", "price", "old_price", "customer_price", "payout",
             "commission_amount", "actions")
HEAD_COLS = ("date_msk", "order_number", "is_premium", "is_ozon_bank", "is_legal", "items", "cluster_to")


def is_ozon_bank(payment):
    """«карта Ozon Банка», «автосписание с карты Ozon Банка при выдаче» → 1."""
    p = (payment or "").lower().replace("ё", "е")
    return 1 if "ozon банк" in p else 0


def selected_schemes(settings=None):
    s = (settings or config.settings()).get("schemes") or ["FBO"]
    return [x for x in SCHEMES if x in s] or ["FBO"]


def fbs_scheme(posting):
    """rFBS — доставка силами продавца или сторонней службой, FBS — службой Озона."""
    t = (posting.get("tpl_integration_type") or "ozon").lower()
    return "FBS" if t == "ozon" else "rFBS"


def order_day(created):
    """Дата заказа по Москве от времени создания (UTC). Озон отдаёт время с «Z»; если зоны нет — это тоже UTC."""
    s = str(created or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$", s):
        s += "Z"
    return ru_date(s)


def _fin_for(products, fin):
    """Финансовые данные товара: по SKU (в financial_data он называется product_id), иначе по порядку."""
    by_sku = {intv(f.get("product_id")): f for f in fin}
    for i, it in enumerate(products):
        f = by_sku.get(intv(it.get("sku")))
        if f is None and i < len(fin) and len(fin) == len(products):
            f = fin[i]
        yield it, f or {}


def _actions(f):
    out = []
    for a in f.get("actions") or []:
        out.append(a if isinstance(a, str) else (a.get("title") or a.get("name") or a.get("id")) if isinstance(a, dict) else a)
    return dumps([a for a in out if a])


def _pct(base, paid):
    """Скидка, % = (база − заплачено) / база × 100."""
    if not base or paid is None:
        return None
    return round((base - paid) / base * 100, 2)


def paid_known(shop, postings):
    """{(отправление, SKU): сколько заплатил покупатель} — из уже загруженного отчёта ЛК."""
    nums = [p.get("posting_number") for p in postings]
    return {(r["posting_number"], r["sku"]): r["customer_price"] for r in db.rows(
        """SELECT posting_number, sku, customer_price FROM hist_fbo_report WHERE shop=? AND customer_price>0
           AND posting_number IN (%s)""" % ",".join("?" * len(nums)), [shop] + nums)}


def parse(shop, postings, scheme_of, paid=None):
    """→ (строки hist_posting, строки hist_posting_item). paid — оплата покупателя из отчёта ЛК (paid_known): API её
    не отдаёт, и без неё цена покупателя пропадала из базы до конца сбора заказов."""
    paid = paid or {}
    heads, out = [], []
    for p in postings:
        scheme = scheme_of(p)
        created = p.get("created_at") or p.get("in_process_at")
        day = order_day(created)
        an = p.get("analytics_data") or {}
        fd = p.get("financial_data") or {}
        cn = p.get("cancellation") or {}
        ext = p.get("external_order") or {}
        items = amount = payout = c_amount = c_base = 0
        has_payout = False
        for it, f in _fin_for(p.get("products") or [], fd.get("products") or []):
            sku = intv(it.get("sku"))
            if not sku:
                continue
            com = f.get("commission") or {}
            q = num(it.get("quantity")) or 0
            price = money(it.get("price"))
            price_src = "posting_product_price" if price is not None else None
            if price is None:
                price = num(f.get("price"))
                price_src = "financial_data_price" if price is not None else None
            items += q
            amount += (price or 0) * q
            cp = num(f.get("customer_price")) or None
            cp_src = "api_financial_data" if cp else None
            rep = paid.get((p.get("posting_number"), sku))
            if rep and (cp is None or abs(cp - rep) >= 0.005):       # как в fbo_report.apply_to_orders
                cp, cp_src = rep, "fbo_report"
            old = num(f.get("old_price"))
            if cp and price:
                c_amount += cp * q
                c_base += price * q
            if f.get("payout") is not None:
                has_payout = True
                payout += num(f.get("payout")) or 0
            out.append({"shop": shop, "scheme": scheme, "posting_number": p.get("posting_number"),
                        "order_number": p.get("order_number"), "sku": sku, "offer_id": it.get("offer_id"),
                        "name": it.get("name"), "created_at": created, "date_msk": day,
                        "status": p.get("status"), "quantity": it.get("quantity"), "price": price,
                        "old_price": old,
                        "customer_price": cp, "price_source": price_src,
                        "customer_price_source": cp_src,
                        "ozon_discount_pct": _pct(price, cp), "buyer_discount_pct": _pct(old, cp),
                        "total_discount_value": num(f.get("total_discount_value")),
                        "total_discount_percent": num(f.get("total_discount_percent")),
                        "commission_amount": num(com.get("amount") if isinstance(com, dict) else f.get("commission_amount")),
                        "commission_percent": num(com.get("percent") if isinstance(com, dict) else f.get("commission_percent")),
                        "payout": num(f.get("payout")), "actions": _actions(f),
                        "is_marketplace_buyout": flag(it.get("is_marketplace_buyout"))})
        pay = an.get("payment_type_group_name")
        heads.append({
            "shop": shop, "posting_number": p.get("posting_number"), "scheme": scheme,
            "order_id": intv(p.get("order_id")), "order_number": p.get("order_number"),
            "created_at": created, "in_process_at": p.get("in_process_at"), "date_msk": day,
            "status": p.get("status"), "substatus": p.get("substatus"),
            "payment_type": pay, "is_ozon_bank": is_ozon_bank(pay) if pay else None,
            "is_premium": flag(an.get("is_premium")), "is_legal": flag(an.get("is_legal")),
            "delivery_type": an.get("delivery_type"), "city": an.get("city"), "region": an.get("region"),
            "cluster_from": fd.get("cluster_from"), "cluster_to": fd.get("cluster_to"),
            "warehouse_id": intv(an.get("warehouse_id")),
            "warehouse_name": an.get("warehouse_name") or an.get("warehouse"),
            "delivery_date_begin": an.get("client_delivery_date_begin") or an.get("delivery_date_begin"),
            "delivery_date_end": an.get("client_delivery_date_end") or an.get("delivery_date_end"),
            "cancel_reason": cn.get("cancel_reason"), "cancellation_initiator": cn.get("cancellation_initiator"),
            "cancellation_type": cn.get("cancellation_type"),
            "is_external": flag(ext.get("is_external")), "platform_name": ext.get("platform_name"),
            "items": items, "amount": round(amount, 2),
            "customer_amount": round(c_amount, 2) if c_base else None,
            "ozon_discount_pct": _pct(c_base, c_amount) if c_base else None, "payout": round(payout, 2) if has_payout else None})
    return heads, out


def first_load_done(shop, scheme_list):
    """Годовая загрузка завершена: есть успешный сбор заказов, начатый до самой ранней записи в hist_posting.

    Если загрузку прервали (обновление, перезапуск), успешного сбора нет — следующий сбор снова возьмёт год
    (повтор не плодит дубли) и пересчитает витрину. После обновления с 0.6.0 hist_posting пуст — тоже год.
    """
    ph = ",".join("?" * len(scheme_list))
    first = db.rows("SELECT MIN(collected_at) t FROM hist_posting WHERE shop=? AND scheme IN (%s)" % ph,
                    [shop] + list(scheme_list))
    first = first and first[0]["t"]
    if not first:
        return False
    return bool(db.rows("""SELECT 1 FROM run_methods WHERE shop=? AND collector='postings' AND status='ok'
                           AND started_at<=? LIMIT 1""", (shop, first)))


def wide_recent(shop):
    """Заказы за все REFETCH_DAYS дней удачно загружались не больше WIDE_EVERY_H часов назад."""
    from . import ads
    at = config.read_json(ads._deep_path(), {}).get("%s:postings_wide" % shop)
    return bool(at) and str(at) >= config.iso(config.now_utc() - timedelta(hours=WIDE_EVERY_H))


def _period(ctx, scheme_list):
    to = config.now_utc()
    have = first_load_done(ctx.code, scheme_list)
    if ctx.extra.get("date_from"):
        days = (to.date() - date.fromisoformat(ctx.extra["date_from"][:10])).days + 1
    elif have:
        days = max(int(ctx.settings["history_days"]), REFETCH_DAYS) + 1
        if ctx.extra.get("short") and not ctx.extra.get("export") and wide_recent(ctx.code):
            days = SHORT_DAYS + 1
    else:
        days = 364          # первый сбор — «хоть раз продавался» за последний год
    since = to - timedelta(days=min(days, 364))
    if have and ctx.extra.get("fresh"):       # просьба соседней программы: только новое с прошлого сбора
        from .. import fresh
        since = fresh.since_of(ctx.code, since, to)
    if not have:
        d = since.strftime("%Y-%m-%d")
        ctx.extra["mart_from"] = min(d, ctx.extra.get("mart_from") or d)
    else:
        # заказы загружены, а витрина за ранние дни не пересчитана (сбор прервали до конца) — дозаполнить
        ph = ",".join("?" * len(scheme_list))
        first = db.rows("SELECT MIN(date_msk) d FROM hist_posting_item WHERE shop=? AND scheme IN (%s)" % ph,
                        [ctx.code] + list(scheme_list))[0]["d"]
        if first and not db.rows("""SELECT 1 FROM mart_daily_sku WHERE shop=? AND date_msk=?
                                    AND orders_all_qty IS NOT NULL LIMIT 1""", (ctx.code, first)):
            ctx.extra["mart_from"] = min(first, ctx.extra.get("mart_from") or first)
    return since.strftime("%Y-%m-%dT%H:%M:%SZ"), to.strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(s):
    """'2026-01-02T03:04:05Z' → секунды (для доли пройденного периода); пусто или не дата — None."""
    from datetime import datetime
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").timestamp()
    except ValueError:
        return None


def _pieces(since, to):
    """Период → куски [(с, по)] подряд, от старых к новым. Короткая догрузка — одним куском."""
    from datetime import datetime
    f = "%Y-%m-%dT%H:%M:%SZ"
    a, end = datetime.strptime(since, f), datetime.strptime(to, f)
    days = (end - a).total_seconds() / 86400
    size = timedelta(days=days if days <= 4 else 2 if days <= 14 else PIECE_DAYS if days <= 62 else 21)
    out = []
    while a < end:
        b = a + size
        if end - b < timedelta(days=1):          # хвост в несколько часов — в последний кусок
            b = end
        out.append((a.strftime(f), b.strftime(f)))
        a = b
    return out or [(since, to)]


def _load(ctx, path, since, to):
    """Все отправления периода, страницами: куски периода — одновременно. Ход для шкалы — сумма по кускам."""
    pieces = _pieces(since, to)
    done, n, whole = {}, 0, max((_ts(to) or 0) - (_ts(since) or 0), 1)

    def source(a, b):
        return lambda: ((a, part) for part in _pages(ctx, path, a, b))
    for a, postings in ahead(ctx, [source(*x) for x in pieces]):
        if postings:
            n += len(postings)
            at = postings[-1].get("created_at") or postings[-1].get("in_process_at") or ""
            done[a] = max(0, (_ts(at) or _ts(a)) - _ts(a))
            step(ctx, min(sum(done.values()), whole), whole, "загружено %s отправлений" % format(n, ",").replace(",", " "))
        yield postings


def _save(ctx, heads, items):
    """Записать и отметить дни витрины, где что-то поменялось: отмена, оплата, выплата по заказам прошлых недель."""
    days, first = set(), []
    for r, o in db.changed("hist_posting_item", items, ITEM_COLS):
        off = lambda x: str(x["status"] or "").startswith("cancelled")  # noqa: E731
        if o is None or any(o[k] != r[k] for k in ITEM_COLS if k != "status") or off(o) != off(r):
            days.add(r["date_msk"])
    for r, o in db.changed("hist_posting", heads, HEAD_COLS):
        days.add(r["date_msk"])
        if o is None or o["cluster_to"] != r["cluster_to"]:
            first.append(r["date_msk"])       # по кластерам витрина смотрит на 28 дней назад — поменялись и следующие дни
    dirty(ctx, days)
    mart_from(ctx, min((d for d in first if d), default=None))
    with db.transaction(db.connect()):
        db.upsert("hist_posting", heads)
        return db.upsert("hist_posting_item", items)


def _pages(ctx, path, since, to):
    """Страницы по курсору. В журнал — ход загрузки каждые 20 страниц (первая загрузка за год идёт долго).
    Защита от зацикливания: курсор повторился или страница целиком из уже виденных отправлений — стоп."""
    cursor, seen_cursors, seen, page, total = "", set(), set(), 0, 0
    while True:
        r = ctx.seller.post(path, {"cursor": cursor, "filter": {"since": since, "to": to}, "limit": PAGE,
                                   "sort_dir": "ASC", "with": WITH})
        postings = r.get("postings") or []
        page += 1
        total += len(postings)
        nums = {p.get("posting_number") for p in postings}
        repeat = bool(nums) and nums <= seen
        seen |= nums
        if page % 20 == 0:
            log.info("%s %s: страница %d, отправлений %d, дошли до %s", ctx.code, path, page, total,
                     (postings[-1].get("created_at") or "")[:10] if postings else "—")
        if repeat:
            log.warning("%s %s: Озон вернул уже загруженные отправления — останавливаюсь на странице %d",
                        ctx.code, path, page)
            break
        yield postings
        cursor = r.get("cursor") or ""
        if not r.get("has_next") or not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
    log.info("%s %s: загружено %d отправлений, %d страниц", ctx.code, path, total, page)


@register(name="postings", title="Заказы по схемам FBO / FBS", group="orders", kind="history",
          schedule="daily", order=30, tables=["hist_posting", "hist_posting_item"])
def run(ctx):
    from .ads import mark_deep
    schemes = selected_schemes(ctx.settings)
    n, begun, froms = 0, config.now_utc(), []
    if "FBO" in schemes:
        since, to = _period(ctx, ["FBO"])
        froms.append(since)
        for part in _load(ctx, "/v3/posting/fbo/list", since, to):
            n += _save(ctx, *parse(ctx.code, part, lambda p: "FBO", paid_known(ctx.code, part)))
        # отчёт ЛК мог загрузиться посреди сбора — проверить, что оплата покупателя у заказов из него
        from .fbo_report import apply_to_orders
        apply_to_orders(ctx.code, since[:10])
    fbs_kinds = [s for s in schemes if s == "FBS"]
    if fbs_kinds:
        since, to = _period(ctx, fbs_kinds)
        froms.append(since)
        for part in _load(ctx, "/v4/posting/fbs/list", since, to):
            heads, items = parse(ctx.code, part, fbs_scheme)
            n += _save(ctx, [r for r in heads if r["scheme"] in fbs_kinds], [r for r in items if r["scheme"] in fbs_kinds])
    if froms and max(froms) <= config.iso(begun - timedelta(days=REFETCH_DAYS)):
        mark_deep(ctx.code, "postings_wide", config.iso(begun))
    return n
