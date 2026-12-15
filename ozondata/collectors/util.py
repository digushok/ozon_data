"""Общие помощники разбора ответов."""
import json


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
