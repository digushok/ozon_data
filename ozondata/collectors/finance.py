"""Финансы: все начисления Озона по дням (/v1/finance/accrual/by-day) — продажи, возвраты, комиссия,
логистика, хранение, реклама, баллы и прочие услуги. Отсюда — выручка и чистая прибыль.

Запрос — один день (Озон отдаёт с 01.01.2022). Каждый раз перекачиваются последние дни (свежие начисления
дописываются), первый раз — год назад; прерванная догрузка продолжается с того дня, где остановилась
(какие дни загружены — в fin_days). Справочник типов начислений — /v1/finance/accrual/types.
"""
import hashlib
import json
import logging
import re
from contextlib import closing
from datetime import date, timedelta
from functools import lru_cache

from .. import config, db
from ..http import ApiError
from . import register
from .util import ahead, step

log = logging.getLogger("ozondata.finance")

FIRST_DAYS = 365          # первая загрузка — год
REFETCH_DAYS = 14         # свежие начисления ещё меняются
MAX_DAYS_PER_RUN = 400

BUCKETS = [  # статья отчёта о прибыли по описанию типа начисления (первое совпадение).
    # Озон отдаёт в name английский код (PayPerClick, Logistic…), русское название — в description: смотрим оба.
    ("disposal", r"утилиз|dispos|utiliz"),
    ("ads", r"реклам|оплат\w* за (?:клик|заказ)|продвижени\w* товар|продвижение в поиске|трафарет|вывод в топ|"
            r"внешнее продвижение|подключение продвижения|бренд-?полк|брендовая полка|payperclick|^promotion$"),
    ("storage", r"хранен|размещен"),
    ("bonus", r"балл|бонус|соинвест|партн[её]рск"),
    ("commission", r"комисси|вознагражден"),
    ("logistics", r"логист|доставк|магистрал|последн|обратн|возврат|сборк|обработк|кросс|достав|отгрузк|приемк|приёмк|"
                  r"перевоз|вывоз"),
]


@lru_cache(maxsize=1024)
def bucket_of(name, description=None):
    n = " ".join(x for x in (description, name) if x).lower().strip()
    for b, rx in BUCKETS:
        if re.search(rx, n):
            return b
    return "services" if n else "other"


def _amt(x):
    if not isinstance(x, dict):
        return None
    try:
        return float(str(x.get("amount")).replace(",", "."))
    except (TypeError, ValueError):
        return None


def parse_day(shop, day, accruals):
    """Ответ by-day → строки hist_accrual (одинаковые строки внутри начисления складываются)."""
    out = {}

    def put(acc, line, kind, amount, sku=None, qty=None, type_id=None, more=False):
        """more — та же строка у другого товара начисления (один SKU двумя строками): штуки тоже складываются."""
        if amount is None:
            return
        k = (acc["accrual_id"], line)
        if k in out:
            out[k]["amount"] = round(out[k]["amount"] + amount, 2)
            if more and qty:
                out[k]["quantity"] = (out[k]["quantity"] or 0) + qty
            return
        out[k] = {"shop": shop, "date_msk": (acc.get("date") or day)[:10], "accrual_id": acc["accrual_id"],
                  "unit_number": acc.get("unit_number"), "category": acc.get("accrued_category"),
                  "delivery_schema": (acc.get("posting") or {}).get("delivery_schema"), "sku": sku,
                  "quantity": qty, "line": line, "kind": kind, "type_id": type_id, "amount": round(amount, 2)}

    for a in accruals or []:
        if a.get("accrual_id") is None:
            continue
        put(a, "total", "total", _amt(a.get("total_amount")) or 0.0)
        for p in (a.get("posting") or {}).get("products") or []:
            sku, q = p.get("sku"), p.get("quantity")
            c = p.get("commission") or {}
            for f in ("seller_price", "sale_price", "sale_amount", "sale_commission", "commission", "bonus",
                      "coinvestment"):
                put(a, "p:%s:%s" % (sku, f), f, _amt(c.get(f)), sku, q, more=True)
            dl = p.get("delivery") or {}
            put(a, "p:%s:delivery_total" % sku, "delivery_total", _amt(dl.get("total_accrued")), sku, q)
            for sv in dl.get("services") or []:
                put(a, "p:%s:svc:%s" % (sku, sv.get("type_id")), "delivery_service", _amt(sv.get("accrued")), sku, q,
                    sv.get("type_id"))
        for it in (a.get("item_fees") or {}).get("fees") or []:
            sku, q = it.get("sku"), it.get("quantity")
            for f in it.get("fees") or []:
                put(a, "i:%s:%s" % (sku, f.get("type_id")), "item_fee", _amt(f.get("accrued")), sku, q, f.get("type_id"))
        nf = a.get("non_item_fee") or {}
        if nf:
            put(a, "n:%s" % nf.get("type_id"), "non_item_fee", _amt(nf.get("accrued")), type_id=nf.get("type_id"))
        for f in (a.get("container_fees") or {}).get("fees") or []:
            put(a, "c:%s" % f.get("type_id"), "container_fee", _amt(f.get("accrued")), type_id=f.get("type_id"))
    return list(out.values())


def load_types(ctx):
    r = ctx.seller.post("/v1/finance/accrual/types", {})
    rows = [{"type_id": t.get("id"), "name": t.get("name"), "description": t.get("description"),
             "bucket": bucket_of(t.get("name"), t.get("description"))} for t in r.get("accrual_types") or [] if t.get("id") is not None]
    return db.upsert("dim_accrual_type", rows)


def _day_pages(ctx, day):
    """Один курсор на день. Последний ответ или ошибка отмечают конец дня для потока записи."""
    path = "/v1/finance/accrual/by-day"
    body, seen = {"date": day}, set()
    for _ in range(1000):
        db.checkpoint()
        try:
            result = ctx.seller.post(path, body)
        except ApiError as e:
            yield day, e
            return
        last = result.get("last_id") or ""
        if not last or not result.get("accruals"):
            yield day, result
            return
        if last in seen:
            yield day, ApiError(0, "Повтор страницы начислений", path)
            return
        seen.add(last)
        yield day, result
        body = {"date": day, "last_id": last}
    yield day, ApiError(0, "Слишком много страниц начислений", path)


def _load_day(ctx, day, excluded, pages=None):
    """Не держать в памяти все страницы дня и не занимать запись в БД в ожидании сети.

    Версия дня (fin_days.revision) — отпечаток его строк: Озон прислал то же самое — день не переписывается и
    отчёт за него не пересчитывается (при ежечасном сборе это почти все дни)."""
    import tempfile
    from .. import rfbs
    count, size, mark = 0, 0, 0
    if pages is None:
        pages = _day_pages(ctx, day)
    with tempfile.SpooledTemporaryFile(max_size=1024 * 1024) as tmp:
        for page_day, result in pages:
            db.checkpoint()
            if day != page_day:
                raise RuntimeError("Нарушен порядок страниц начислений за " + day)
            if isinstance(result, ApiError):
                raise result
            acc = result.get("accruals") or []
            count += len(acc)
            last = result.get("last_id") or ""
            rows = rfbs.keep_accruals(ctx.code, parse_day(ctx.code, day, acc), excluded)
            size += len(rows)
            for r in rows:         # сумма, а не цепочка: порядок строк в ответе Озона не важен
                mark += int.from_bytes(hashlib.sha256(json.dumps(r, sort_keys=True).encode()).digest()[:16], "big")
            if not last or not acc:
                break
            tmp.write(json.dumps(rows, ensure_ascii=False).encode("utf-8") + b"\n")
            del rows, acc, result
        else:
            raise RuntimeError("Оборвался поток начислений за " + day)

        c = db.connect()
        revision = "%x-%d-%d" % (mark % (1 << 128), size, count)
        if db.rows("SELECT 1 FROM fin_days WHERE shop=? AND date_msk=? AND revision=?", (ctx.code, day, revision)):
            return size
        tmp.seek(0)
        n = 0
        with db.transaction(c):
            c.execute("DELETE FROM hist_accrual WHERE shop=? AND date_msk=?", (ctx.code, day))
            for page in tmp:
                db.checkpoint()
                n += db.upsert("hist_accrual", json.loads(page))
            n += db.upsert("hist_accrual", rows)
            db.upsert("fin_days", [{"shop": ctx.code, "date_msk": day, "accruals": count,
                                    "revision": revision, "mart_pending": 1}])
        return n


def days_to_load(shop, today, settings, date_from=None):
    """Дни для загрузки, от свежих к старым: последние REFETCH_DAYS — всегда, остальное за год — если не загружено."""
    first = date_from and date.fromisoformat(date_from[:10])
    start = first or (today - timedelta(days=FIRST_DAYS))
    start = max(start, date(2022, 1, 1))
    from .. import rfbs
    have = {r["date_msk"] for r in db.rows("SELECT date_msk FROM fin_days WHERE shop=? AND COALESCE(revision,'')<>?",
                                           (shop, rfbs.RELOAD))}
    refetch = max(REFETCH_DAYS, int(settings.get("history_days") or 0))
    out, d = [], today - timedelta(days=1)
    while d >= start:
        s = d.isoformat()
        if first or (today - d).days <= refetch or s not in have:
            out.append(s)
        d -= timedelta(days=1)
    return out[:MAX_DAYS_PER_RUN]


@register(name="finance", title="Финансы: начисления Озона по дням", group="finance", kind="history",
          schedule="daily", order=70, tables=["hist_accrual", "dim_accrual_type", "fin_days"])
def run(ctx):
    try:
        load_types(ctx)
    except ApiError as e:
        log.warning("%s: справочник начислений: %s", ctx.code, e)
    today = config.now_msk().date()
    days = days_to_load(ctx.code, today, ctx.settings, ctx.extra.get("date_from"))
    n, earliest, errors = 0, None, []
    from .. import rfbs
    ex = rfbs.skus(ctx.code)
    # Дни независимы. Все страницы одного дня идут подряд, свежие дни записываются первыми.
    sources = [lambda day=d: _day_pages(ctx, day) for d in days]
    with closing(ahead(ctx, sources, width=3, ordered=True)) as pages:
        for k, day in enumerate(days):
            step(ctx, k, len(days), "день %s (%d из %d)" % (day, k + 1, len(days)))
            try:
                n += _load_day(ctx, day, ex, pages)
            except ApiError as e:
                if e.no_access:
                    raise
                errors.append("%s: %s" % (day, e))
                log.warning("%s: начисления за %s: %s", ctx.code, day, e)
                if len(errors) >= 5 and not n:
                    break
                continue
            earliest = day
    # После остановки не пропустить ранее записанные дни за пределами обычного окна.
    pending = db.rows("SELECT MIN(date_msk) d FROM fin_days WHERE shop=? AND mart_pending=1", (ctx.code,))[0]["d"]
    if pending:
        earliest = min(pending, earliest or pending)
    if earliest:
        ctx.extra["mart_from"] = min(earliest, ctx.extra.get("mart_from") or earliest)
    if errors and not n:
        raise ApiError(0, "; ".join(errors)[:900], "/v1/finance/accrual/by-day")
    return n
