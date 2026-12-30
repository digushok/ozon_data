"""Общие помощники разбора ответов."""
import json
import queue
import threading
from collections import deque


def num(v):
    """'123.45' / 123 / '' / None → float или None."""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def intv(v):
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None


def flag(v):
    if v is None:
        return None
    return 1 if bool(v) else 0


def money(v):
    """{'amount': '12.5', 'currency': 'RUB'} или число → float."""
    if isinstance(v, dict):
        return num(v.get("amount"))
    return num(v)


def dumps(v):
    if v in (None, [], {}):
        return None
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def chunks(seq, n):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def step(ctx, done=None, total=None, text=""):
    """Ход внутри сборщика для шкалы сбора (у контекста в тестах метода может не быть)."""
    fn = getattr(ctx, "step", None)
    if fn:
        try:
            fn(done, total, text)
        except Exception:
            pass


def dirty(ctx, days):
    """Дни витрины, которые изменились задним числом: пересчитываются только они, а не всё с самого раннего."""
    ctx.extra.setdefault("mart_days", set()).update(d for d in days if d)


def save_feedback(ctx, table, pages, parse, cols, since):
    """Отзывы и вопросы. При первом сборе нужен первый день, при повторном — изменения счётчиков."""
    from .. import db, rfbs
    excluded = rfbs.skus(ctx.code)
    n, first = 0, None
    for page in pages:
        rows = rfbs.keep(ctx.code, parse(ctx.code, page), excluded=excluded)
        if since is None:
            day = min((r["date_msk"] for r in rows if r["date_msk"]), default=None)
            if day and (not first or day < first):
                first = day
        else:
            changed = db.changed(table, rows, cols)
            mart_from(ctx, min((x["date_msk"] for pair in changed for x in pair if x and x["date_msk"]),
                               default=None))
        n += db.upsert(table, rows)
    if first:
        start = db.rows("SELECT MIN(date_msk) d FROM mart_daily_sku WHERE shop=?", (ctx.code,))[0]["d"]
        mart_from(ctx, max(first, start) if start else first)
    return n


def mart_from(ctx, day):
    """Витрину пересчитать с этого дня и до сегодня."""
    if day:
        ctx.extra["mart_from"] = min(day, ctx.extra.get("mart_from") or day)


def ahead(ctx, sources, width=4, *, ordered=False):
    """Ответы Озона по нескольким кускам периода сразу: sources — функции-генераторы, каждая идёт по своим страницам.

    Запросы — в width потоках (лимит запросов общий на ключ), а разбор и запись в базу остаются в потоке сборщика.
    Очередь короткая: если база не успевает, загрузка ждёт. ordered — отдать куски в исходном порядке
    (важно для начислений и когда один товар может встретиться в нескольких ответах).
    Без ctx.io (проба, тесты метода) — по очереди в этом же потоке."""
    io = getattr(ctx, "io", None)
    if io is None or len(sources) < 2:
        for s in sources:
            yield from s()
        return
    from .. import db
    width = min(width, len(sources))
    stop = threading.Event()
    if ordered:
        # Каждый поток имеет место для следующей страницы, даже если прочие уже заполнили свои очереди.
        worklists = [deque(sources[i::width]) for i in range(width)]
        queues = [queue.Queue(maxsize=1) for _ in range(width)]
    else:
        worklists = [deque(sources)] * width
        queues = [queue.Queue(maxsize=width * 2)] * width

    def put(out, kind, value):
        while not stop.is_set():
            try:
                return out.put((kind, value), timeout=.1)
            except queue.Full:
                pass

    def work(todo, out):
        try:
            with io():
                while todo and not stop.is_set():
                    try:
                        s = todo.popleft()
                    except IndexError:
                        break
                    for x in s():
                        put(out, "item", x)
                        if stop.is_set():
                            break
                    if ordered and todo:
                        put(out, "next", None)
            put(out, "end", None)
        except BaseException as e:             # и «Остановить» тоже: решает поток сборщика
            put(out, "error", e)
        finally:
            db.close_all()
    threads = [threading.Thread(target=work, args=pair, daemon=True, name=threading.current_thread().name)
               for pair in zip(worklists, queues)]
    for t in threads:
        t.start()
    left, lane = len(threads), 0
    try:
        while left:
            db.checkpoint()
            try:
                kind, x = queues[lane].get(timeout=.1)
            except queue.Empty:
                continue
            if kind == "error":
                raise x
            if kind in ("next", "end"):
                lane = (lane + 1) % width
                if kind == "end":
                    left -= 1
            else:
                yield x
    finally:
        stop.set()
        for t in threads:
            t.join()


def post_batches(ctx, path, parts, field="skus"):
    """Независимые пачки SKU/товаров. Строки пишутся в порядке исходного списка."""
    def fetch(part):
        yield ctx.seller.post(path, {field: [str(s) for s in part]})

    return ahead(ctx, [lambda part=p: fetch(part) for p in parts], width=3, ordered=True)
