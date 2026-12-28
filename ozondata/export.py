"""Выгрузка таблиц за период: CSV (для Excel), XLSX, Parquet.

Магазин: в CSV и XLSX — колонка shop_name (название), внутреннего ключа shop там нет;
в Parquet (для программ) — обе колонки, shop и shop_name.

CSV: UTF-8 с BOM, разделитель «;», десятичная запятая — русский Excel открывает двойным щелчком.
В pandas: pd.read_csv(path, sep=";", decimal=",").
Можно выбрать десятичную точку (decimal=".") — тогда pd.read_csv(path, sep=";").
"""
import csv
import os
import zipfile
from datetime import date, datetime, timedelta

from . import config, db, parquet, xlsx

FORMATS = ("csv", "xlsx", "parquet")
# что отдаётся из папки выгрузок: архивы таблиц и файлы «По часам и минутам» (bytime)
SERVED = {".zip": "application/zip", ".csv": "text/csv; charset=utf-8",
          ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


def _period_where(t, date_from, date_to):
    col = t.get("period")
    if not col or not (date_from or date_to):
        return "", []
    where, args = [], []
    if date_from:
        where.append("%s >= ?" % col)
        args.append(str(date_from))
    if date_to:
        nxt = (date.fromisoformat(str(date_to)[:10]) + timedelta(days=1)).isoformat()
        where.append("%s < ?" % col)
        args.append(nxt)
    return " AND ".join(where), args


def query(table, date_from=None, date_to=None, shops=None, keep_key=True):
    t = db.TABLE_BY_NAME[table]
    cols = [c[0] for c in t["columns"]]
    where, args = [], []
    w, a = _period_where(t, date_from, date_to)
    if w:
        where.append(w)
        args += a
    if shops and "shop" in cols:
        where.append("shop IN (%s)" % ",".join("?" * len(shops)))
        args += list(shops)
    order = [k for k in t["key"]]
    spec = list(t["columns"])
    sel = list(cols)
    if "shop" in cols:
        from . import shops as shops_mod
        names = sorted(shops_mod.all_names().items())
        case = "CASE shop %s ELSE shop END" % " ".join("WHEN ? THEN ?" for _ in names) if names else "shop"
        i = cols.index("shop") + 1
        sel.insert(i, case + " AS shop_name")
        cols = cols[:i] + ["shop_name"] + cols[i:]
        spec.insert(i, ("shop_name", "TEXT", "Название магазина"))
        args = [x for pair in names for x in pair] + args
        if not keep_key:            # CSV и XLSX смотрят люди — внутренний ключ не показываем
            del sel[i - 1], cols[i - 1], spec[i - 1]
    sql = "SELECT %s FROM %s%s ORDER BY %s" % (", ".join(sel), table,
                                              (" WHERE " + " AND ".join(where)) if where else "",
                                              ", ".join(order))
    return cols, spec, sql, args


def _iter(sql, args):
    cur = db.connect().execute(sql, args)
    while True:
        batch = cur.fetchmany(500)
        if not batch:
            break
        for r in batch:
            yield tuple(r)


def _csv_value(v, decimal):
    if v is None:
        return ""
    if isinstance(v, float):
        s = repr(v)
        if s.endswith(".0"):
            s = s[:-2]
        return s.replace(".", decimal) if decimal != "." else s
    return v


def write_table(table, fmt, folder, date_from=None, date_to=None, shops=None, decimal=","):
    cols, spec, sql, args = query(table, date_from, date_to, shops, keep_key=(fmt == "parquet"))
    path = os.path.join(folder, "%s.%s" % (table, fmt))
    if fmt == "csv":
        n = 0
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f, delimiter=";", quoting=csv.QUOTE_MINIMAL)
            w.writerow(cols)
            for r in _iter(sql, args):
                w.writerow([_csv_value(v, decimal) for v in r])
                n += 1
    elif fmt == "xlsx":
        n = xlsx.write(path, [(table, cols, _iter(sql, args))])
    elif fmt == "parquet":
        pcols = [(c[0], parquet.sqlite_type(c[1])) for c in spec]
        n = parquet.write(path, pcols, _iter(sql, args))
    else:
        raise ValueError("Формат: csv, xlsx или parquet")
    return path, n


def export(tables, fmt="csv", date_from=None, date_to=None, shops=None, decimal=",", out_dir=None):
    """Выгрузить таблицы в папку exports/YYYY-MM-DD_HHMMSS и упаковать в zip. Возвращает сводку."""
    if fmt not in FORMATS:
        raise ValueError("Формат: csv, xlsx или parquet")
    if not tables or tables == ["all"]:
        tables = [t["name"] for t in db.TABLES if t["kind"] != "service"]
    for t in tables:
        if t not in db.TABLE_BY_NAME:
            raise ValueError("Нет таблицы %s" % t)
    stamp = config.now_msk().strftime("%Y-%m-%d_%H%M%S")
    folder = out_dir or os.path.join(config.EXPORT_DIR, "%s_%s" % (stamp, fmt))
    os.makedirs(folder, exist_ok=True)
    files = []
    for t in tables:
        path, n = write_table(t, fmt, folder, date_from, date_to, shops, decimal)
        files.append({"table": t, "file": os.path.basename(path), "rows": n})
    zpath = folder.rstrip(os.sep) + ".zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            z.write(os.path.join(folder, f["file"]), f["file"])
    return {"folder": folder, "zip": zpath, "files": files,
            "created": datetime.now(config.MSK).strftime("%Y-%m-%d %H:%M")}


def list_exports():
    out = []
    if not os.path.isdir(config.EXPORT_DIR):
        return out
    for name in sorted(os.listdir(config.EXPORT_DIR), reverse=True):
        if name.endswith(tuple(SERVED)):
            p = os.path.join(config.EXPORT_DIR, name)
            out.append({"name": name, "size": os.path.getsize(p)})
    return out[:30]
