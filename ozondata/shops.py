"""Магазины: ключи Seller API и Performance API, найденные возможности.

Хранятся в DATA_DIR/shops.json (на сервере — в томе /data, в git не попадают).
Добавить магазин = новая запись (через «Настройки» или CLI). Код магазина назначается сам и
не меняется — это внутренний ключ в колонке shop всех таблиц; людям показывается только название.
Соответствие «код → название» (без ключей API) пишется в таблицу dim_shop — её читают соседние программы.
"""
from datetime import date
import logging
import os
import re
import threading

from . import config

_lock = threading.Lock()
log = logging.getLogger("ozondata.shops")
_names_cache = {"key": None, "names": {}}

FIELDS = ("code", "name", "client_id", "api_key", "perf_client_id", "perf_client_secret", "enabled")
SECRET = ("api_key", "perf_client_secret")


def _load():
    d = config.read_json(config.SHOPS_PATH, {})
    d.setdefault("shops", [])
    return d


def all_shops(enabled_only=False):
    with _lock:
        shops = _load()["shops"]
    return [s for s in shops if s.get("enabled", True)] if enabled_only else shops


def get(code):
    for s in all_shops():
        if s["code"] == code:
            return s
    return None


def by_name(name):
    name = (name or "").strip().lower()
    for s in all_shops():
        if (s.get("name") or "").strip().lower() == name:
            return s
    return None


def names():
    """Код → название (для подписей и журнала). Перечитывается, только когда shops.json изменился."""
    try:
        st = os.stat(config.SHOPS_PATH)
        key = (config.SHOPS_PATH, st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    if _names_cache["key"] != key:
        _names_cache["names"] = {s["code"]: s.get("name") or s["code"] for s in all_shops()}
        _names_cache["key"] = key
    return _names_cache["names"]


def all_names():
    """Код → название для всех магазинов, включая удалённые (их названия хранит dim_shop)."""
    from . import db
    try:
        out = {r["shop"]: r["name"] for r in db.rows("SELECT shop, name FROM dim_shop")}
    except Exception:
        out = {}
    out.update(names())
    return out


def label(code):
    """Название магазина по коду (код, только если магазина уже нет)."""
    return names().get(code, code)


def labels(codes):
    return ", ".join(label(c.strip()) for c in str(codes or "").split(",") if c.strip())


def resolve(arg):
    """'all' → все включённые; название магазина (или несколько через запятую) → эти магазины."""
    if not arg or arg == "all":
        return all_shops(enabled_only=True)
    whole = get(str(arg).strip()) or by_name(arg)      # код (внутренние вызовы) или название целиком
    if whole:
        return [whole]
    out = []
    for code in str(arg).split(","):
        s = get(code.strip()) or by_name(code)
        if not s:
            raise ValueError("Нет магазина %s" % code)
        out.append(s)
    return out


def _dim_codes():
    from . import db
    try:
        return {r["shop"] for r in db.rows("SELECT shop FROM dim_shop")}
    except Exception:
        return set()


def next_code():
    used = {s["code"] for s in all_shops()} | _dim_codes()
    n = 1
    while "M%d" % n in used:
        n += 1
    return "M%d" % n


def save(data):
    """Создать или обновить магазин. Пустой секрет при обновлении не стирает сохранённый."""
    with _lock:
        d = _load()
        code = (data.get("code") or "").strip().upper()
        if code and not re.fullmatch(r"[A-Z0-9_]{1,12}", code):
            raise ValueError("Код магазина — латинские буквы и цифры, до 12 символов (например M3)")
        cur = next((s for s in d["shops"] if s["code"] == code), None) if code else None
        if cur is None:
            if not code:
                used = {s["code"] for s in d["shops"]}
                code = _old_code(data.get("name"), used)    # магазин добавили заново — прежние данные снова его
            if not code:
                used |= _dim_codes()      # код удалённого магазина новому не отдаём — у того своя история
                n = 1
                while "M%d" % n in used:
                    n += 1
                code = "M%d" % n
            cur = {"code": code, "enabled": True, "caps": {}}
            d["shops"].append(cur)
        for k in FIELDS:
            if k == "code" or k not in data or data[k] is None:
                continue
            v = data[k]
            if isinstance(v, str):
                v = v.strip()
            if k in SECRET and not v and cur.get(k):
                continue
            cur[k] = v
        if not cur.get("name"):
            cur["name"] = "Магазин %s" % code.lstrip("M")
        low = cur["name"].strip().lower()
        if any(s is not cur and (s.get("name") or "").strip().lower() == low for s in d["shops"]):
            raise ValueError("Магазин «%s» уже есть — дайте другое название" % cur["name"])
        config.write_json(config.SHOPS_PATH, d)
        out = dict(cur)
    sync_dim()
    return out


def set_caps(code, caps):
    with _lock:
        d = _load()
        for s in d["shops"]:
            if s["code"] == code:
                s["caps"] = caps
        config.write_json(config.SHOPS_PATH, d)


def _tax_fields(tax):
    mode = (tax or {}).get("mode") or "none"
    if mode not in ("none", "income", "profit"):
        raise ValueError("Налог: none, income или profit")
    base = (tax or {}).get("base") or "all"
    if base not in ("all", "paid"):
        raise ValueError("База налога: all (с баллами Озона) или paid (без баллов)")

    def num(k, default, hi):
        v = (tax or {}).get(k)
        v = default if v in (None, "") else float(str(v).replace(",", "."))
        if not 0 <= v <= hi:
            raise ValueError("Ставка вне диапазона 0–%s %%" % hi)
        return v
    return {"mode": mode, "rate": num("rate", 6, 100), "min_rate": num("min_rate", 1, 100), "vat": num("vat", 0, 50),
            "base": base}


def _day(v):
    if not v:
        return ""
    try:
        return date.fromisoformat(str(v)).isoformat()
    except ValueError:
        raise ValueError("Дата «действует с» — в виде ГГГГ-ММ-ДД")


def set_tax(code, tax):
    """Налог магазина: mode none/income/profit, rate %, min_rate % (минимальный налог с выручки), vat % (НДС),
    base all/paid — выручка для налога с баллами Озона или без них.

    Ставки по датам: без from меняются начальные (действуют с самого начала), с from — действующие с этого дня
    (periods). was — прежняя дата, если её переносят; delete — убрать ставки с этой даты."""
    tax = tax or {}
    since, was, drop = _day(tax.get("from")), _day(tax.get("was")), _day(tax.get("delete"))
    fields = None if drop else _tax_fields(tax)
    with _lock:
        d = _load()
        for s in d["shops"]:
            if s["code"] == code:
                old = dict(s.get("tax") or _tax_fields({}))
                periods = {p["from"]: p for p in old.pop("periods", None) or []}
                if drop:
                    periods.pop(drop, None)
                    t = old
                elif since:
                    if was and was != since:
                        periods.pop(was, None)
                    periods[since] = dict(fields, **{"from": since})
                    t = old
                else:
                    t = fields
                if periods:
                    t["periods"] = [periods[k] for k in sorted(periods)]
                s["tax"] = t
                break
        else:
            raise ValueError("Нет такого магазина")
        config.write_json(config.SHOPS_PATH, d)
    return t


def delete(code):
    with _lock:
        d = _load()
        d["shops"] = [s for s in d["shops"] if s["code"] != code]
        config.write_json(config.SHOPS_PATH, d)
    sync_dim()


def _old_code(name, used):
    """Код удалённого магазина с тем же названием из dim_shop (после восстановления из копии без shops.json)."""
    from . import db
    name = (name or "").strip().lower()
    if not name:
        return None
    try:
        for r in db.rows("SELECT shop, name FROM dim_shop ORDER BY shop"):
            if r["shop"] not in used and (r["name"] or "").strip().lower() == name:
                return r["shop"]
    except Exception:
        pass
    return None


def sync_dim():
    """Таблица dim_shop: код → название и признак «включён». Секретов не пишет.
    Удалённый магазин остаётся строкой с enabled=0 — его история в таблицах никуда не девается."""
    from . import db
    try:
        now = config.iso(config.now_utc())
        have = {r["shop"]: r for r in db.rows("SELECT shop, name, enabled FROM dim_shop")}
        rows = []
        cur = all_shops()
        for s in cur:
            row = {"shop": s["code"], "name": s.get("name") or s["code"], "enabled": 1 if s.get("enabled", True) else 0}
            old = have.get(s["code"])
            if not old or old["name"] != row["name"] or old["enabled"] != row["enabled"]:
                rows.append(dict(row, updated_at=now))
        codes = {s["code"] for s in cur}
        for code, old in have.items():
            if code not in codes and old["enabled"]:
                rows.append({"shop": code, "name": old["name"], "enabled": 0, "updated_at": now})
        db.upsert("dim_shop", rows)
        return len(rows)
    except Exception:
        log.exception("Таблица dim_shop не обновилась")
        return 0


def public(s):
    """Для интерфейса: без секретов, только признак, что они заданы."""
    out = {k: s.get(k) for k in ("code", "name", "client_id", "perf_client_id", "enabled")}
    out["has_api_key"] = bool(s.get("api_key"))
    out["has_perf_secret"] = bool(s.get("perf_client_secret"))
    out["api_key_tail"] = (s.get("api_key") or "")[-4:]
    out["caps"] = s.get("caps") or {}
    out["tax"] = s.get("tax") or {"mode": "none", "rate": 6, "min_rate": 1, "vat": 0}
    return out
