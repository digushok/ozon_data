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


def mart_from(ctx, day):
    """Витрину пересчитать с этого дня и до сегодня."""
    if day:
        ctx.extra["mart_from"] = min(day, ctx.extra.get("mart_from") or day)


def ahead(ctx, sources, width=4):
    """Ответы Озона по нескольким кускам периода сразу: sources — функции-генераторы, каждая идёт по своим страницам.

    Запросы — в width потоках (лимит запросов общий на ключ), а разбор и запись в базу остаются в потоке сборщика.
    Очередь короткая: если база не успевает, загрузка ждёт. Порядок кусков не гарантируется.
    Без ctx.io (проба, тесты метода) — по очереди в этом же потоке."""
    io = getattr(ctx, "io", None)
    if io is None or len(sources) < 2:
        for s in sources:
            yield from s()
        return
    from .. import db
    todo, out, stop = deque(sources), queue.Queue(maxsize=width * 2), threading.Event()

    def put(kind, value):
        while not stop.is_set():
            try:
                return out.put((kind, value), timeout=.1)
            except queue.Full:
                pass

    def work():
        try:
            with io():
                while todo and not stop.is_set():
                    try:
                        s = todo.popleft()
                    except IndexError:
                        break
                    for x in s():
                        put("item", x)
                        if stop.is_set():
                            break
            put("end", None)
        except BaseException as e:             # и «Остановить» тоже: решает поток сборщика
            put("error", e)
        finally:
            db.close_all()
    threads = [threading.Thread(target=work, daemon=True, name=threading.current_thread().name)
               for _ in range(min(width, len(sources)))]
    for t in threads:
        t.start()
    left = len(threads)
    try:
        while left:
            db.checkpoint()
            try:
                kind, x = out.get(timeout=.1)
            except queue.Empty:
                continue
            if kind == "error":
                raise x
            if kind == "end":
                left -= 1
            else:
                yield x
    finally:
        stop.set()
        for t in threads:
            t.join()
