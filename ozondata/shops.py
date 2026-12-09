"""Магазины: ключи Seller API и Performance API, найденные возможности.

Хранятся в DATA_DIR/shops.json (на сервере — в томе /data, в git не попадают).
Добавить магазин = новая запись (через «Настройки» или CLI). Код магазина (M1, M2, …) —
короткое имя, которое пишется в колонку shop во всех таблицах и не меняется.
"""
import re
import threading

from . import config

_lock = threading.Lock()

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


def resolve(arg):
    """'all' → все включённые; 'M1' или 'M1,M2' → эти магазины."""
    if not arg or arg == "all":
        return all_shops(enabled_only=True)
    out = []
    for code in str(arg).split(","):
        s = get(code.strip()) or by_name(code)
        if not s:
            raise ValueError("Нет магазина %s" % code)
        out.append(s)
    return out


def next_code():
    used = {s["code"] for s in all_shops()}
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
            cur["name"] = code
        config.write_json(config.SHOPS_PATH, d)
        return dict(cur)


def set_caps(code, caps):
    with _lock:
        d = _load()
        for s in d["shops"]:
            if s["code"] == code:
                s["caps"] = caps
        config.write_json(config.SHOPS_PATH, d)


def set_tax(code, tax):
    """Налог магазина: mode none/income/profit, rate %, min_rate % (минимальный налог с выручки), vat % (НДС)."""
    mode = (tax or {}).get("mode") or "none"
    if mode not in ("none", "income", "profit"):
        raise ValueError("Налог: none, income или profit")

    def num(k, default, hi):
        v = (tax or {}).get(k)
        v = default if v in (None, "") else float(str(v).replace(",", "."))
        if not 0 <= v <= hi:
            raise ValueError("Ставка вне диапазона 0–%s %%" % hi)
        return v
    t = {"mode": mode, "rate": num("rate", 6, 100), "min_rate": num("min_rate", 1, 100), "vat": num("vat", 0, 50)}
    with _lock:
        d = _load()
        for s in d["shops"]:
            if s["code"] == code:
                s["tax"] = t
                break
        else:
            raise ValueError("Нет магазина %s" % code)
        config.write_json(config.SHOPS_PATH, d)
    return t


def delete(code):
    with _lock:
        d = _load()
        d["shops"] = [s for s in d["shops"] if s["code"] != code]
        config.write_json(config.SHOPS_PATH, d)


def public(s):
    """Для интерфейса: без секретов, только признак, что они заданы."""
    out = {k: s.get(k) for k in ("code", "name", "client_id", "perf_client_id", "enabled")}
    out["has_api_key"] = bool(s.get("api_key"))
    out["has_perf_secret"] = bool(s.get("perf_client_secret"))
    out["api_key_tail"] = (s.get("api_key") or "")[-4:]
    out["caps"] = s.get("caps") or {}
    out["tax"] = s.get("tax") or {"mode": "none", "rate": 6, "min_rate": 1, "vat": 0}
    return out
