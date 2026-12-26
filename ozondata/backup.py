"""Резервная копия папки данных: «Данные → Скачать всю базу».

Что можно взять (PARTS): базу (согласованная копия через sqlite backup — даже во время сбора),
настройки, список магазинов без ключей, полный shops.json с ключами, сырые ответы raw/, журналы logs/.
Только база → обычный .db; иначе — zip с README.txt. Zip пишется потоково во временный файл
в EXPORT_DIR (имя backup_tmp_*, в списке выгрузок не виден), после отдачи удаляется;
оставшиеся от прерванных скачиваний чистит cleanup() при запуске.
"""
import json
import os
import sqlite3
import tempfile
import time
import zipfile

from . import config, db, shops

TMP_PREFIX = "backup_tmp_"
# сырые ответы по умолчанию берём, только если их немного
RAW_DEFAULT_MAX = 100 * 1024 * 1024

PARTS = [
    ("db", "База ozon.db"),
    ("settings", "Настройки"),
    ("shops", "Магазины без ключей"),
    ("keys", "Ключи API магазинов"),
    ("raw", "Сырые ответы Ozon"),
    ("logs", "Журналы"),
]
PART_KEYS = [k for k, _ in PARTS]


def _dir_size(path):
    total = n = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
                n += 1
            except OSError:
                pass
    return total, n


def _fsize(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def info():
    """Размеры частей и что включено по умолчанию — для окна выбора."""
    raw, raw_n = _dir_size(config.RAW_DIR)
    logs, logs_n = _dir_size(config.LOG_DIR)
    size = {
        "db": _fsize(config.DB_PATH) + _fsize(config.DB_PATH + "-wal"),
        "settings": len(_settings_text().encode("utf-8")),
        "shops": _fsize(config.SHOPS_PATH),
        "keys": _fsize(config.SHOPS_PATH),
        "raw": raw, "logs": logs,
    }
    files = {"raw": raw_n, "logs": logs_n}
    default = {"db": True, "settings": True, "shops": True, "keys": False,
               "raw": raw <= RAW_DEFAULT_MAX, "logs": False}
    return {"parts": [{"key": k, "title": t, "size": size[k], "files": files.get(k), "default": default[k]}
                      for k, t in PARTS],
            "shops": len(shops.all_shops())}


def parse_parts(v):
    """'db,settings' или список → проверенный набор частей (в порядке PARTS)."""
    if isinstance(v, str):
        v = v.split(",")
    want = {str(x).strip() for x in (v or []) if str(x).strip()}
    bad = want - set(PART_KEYS)
    if bad:
        raise ValueError("Неизвестная часть копии: %s" % ", ".join(sorted(bad)))
    if not want:
        raise ValueError("Ничего не выбрано")
    return [k for k in PART_KEYS if k in want]


def _tmp(suffix):
    os.makedirs(config.EXPORT_DIR, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix=TMP_PREFIX, suffix=suffix, dir=config.EXPORT_DIR)
    os.close(fd)
    return path


class Meter:
    """Ход сборки копии в байтах — для шкалы. total — оценка заранее по размерам частей."""

    def __init__(self, total, on_step=None):
        self.total, self.done, self.on_step, self.text = max(int(total), 1), 0, on_step, ""

    def add(self, n, text=None):
        self.done += int(n)
        if text is not None:
            self.text = text
        if self.on_step:
            self.on_step(min(self.done, self.total - 1), self.total, self.text)


def db_snapshot(meter=None):
    """Копия базы (через backup — согласованная даже во время сбора). meter — ход по страницам базы."""
    path = _tmp(".db")
    try:
        dst = sqlite3.connect(path)
        try:
            if meter:
                src = db.connect()
                psize = src.execute("PRAGMA page_size").fetchone()[0]
                last = [0]

                def prog(_status, remaining, total):
                    done = total - remaining
                    meter.add((done - last[0]) * psize, "Копия базы")
                    last[0] = done
                src.backup(dst, pages=4096, progress=prog)
            else:
                db.connect().backup(dst)
        finally:
            dst.close()
    except Exception:
        _remove(path)
        raise
    return path


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def cleanup(max_age=0):
    """Удалить временные файлы копий (оставшиеся от прерванных скачиваний). max_age — старше скольких секунд."""
    if not os.path.isdir(config.EXPORT_DIR):
        return 0
    n = 0
    now = time.time()
    for name in os.listdir(config.EXPORT_DIR):
        p = os.path.join(config.EXPORT_DIR, name)
        if name.startswith(TMP_PREFIX) and os.path.isfile(p) and now - os.path.getmtime(p) >= max_age:
            _remove(p)
            n += 1
    return n


def _settings_text():
    """settings.json под блокировкой настроек; если файла ещё нет — действующие настройки (по умолчанию)."""
    with config._lock:
        try:
            with open(config.SETTINGS_PATH, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            pass
    return json.dumps(config.settings(), ensure_ascii=False, indent=2)


def _shops_text():
    """Полный shops.json (с ключами) под блокировкой магазинов."""
    with shops._lock:
        try:
            with open(config.SHOPS_PATH, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            return json.dumps({"shops": []}, ensure_ascii=False, indent=2)


def shops_public():
    """Магазины без секретов и без Client-Id: код, название, включён, налог."""
    out = []
    for s in shops.all_shops():
        out.append({"code": s.get("code"), "name": s.get("name"), "enabled": s.get("enabled", True),
                    "tax": s.get("tax") or {}})
    return {"shops": out}


def _readme(parts, stamp):
    lines = [
        "Резервная копия «Статистики Ozon» от %s (МСК)" % stamp,
        "",
        "Что лежит в архиве:",
    ]
    desc = {
        "db": "ozon.db — база SQLite со всеми собранными данными (согласованная копия).",
        "settings": "settings.json — настройки: расписание, пороги журнала событий, ручные даты старта партий и прочее.",
        "shops": "shops_public.json — список магазинов без ключей (код, название, включён, налог). "
                 "Это справка: для восстановления ключи придётся ввести заново в «Настройках».",
        "keys": "shops.json — магазины с КЛЮЧАМИ API. Файл даёт доступ к кабинетам Озона: "
                "храните архив в закрытом месте и никому не пересылайте.",
        "raw": "raw/ — сжатые исходные ответы Озона.",
        "logs": "logs/ — журналы программы.",
    }
    for k in parts:
        lines.append("  - " + desc[k])
    lines += [
        "",
        "Как восстановить:",
        "  1. Остановите программу (на сервере: docker compose stop или остановите контейнер в OMV).",
        "  2. Положите файлы из архива в папку данных (data/, на сервере — папка, подключённая как /data),",
        "     сохраняя структуру: ozon.db, settings.json, shops.json, папки raw/ и logs/ — прямо в неё.",
        "     Старые ozon.db-wal и ozon.db-shm рядом с базой удалите, если они есть.",
    ]
    if "keys" not in parts:
        lines.append("     shops.json в этой копии нет: после запуска добавьте магазины и ключи в «Настройках»"
                     " под теми же названиями, что в shops_public.json, — собранные данные снова к ним привяжутся.")
    lines += [
        "  3. Запустите программу. Расписание продолжит сбор, недостающие дни догрузятся сами.",
        "",
    ]
    return "\r\n".join(lines)


CHUNK = 4 * 1024 * 1024


def _write(z, path, arc, compress, meter=None, text=""):
    """Файл в архив; большой — кусками, чтобы шкала шла и по одному большому файлу (база в сотни МБ)."""
    if meter is None or _fsize(path) < 2 * CHUNK:
        z.write(path, arc, compress)
        if meter:
            meter.add(_fsize(path), text)
        return
    zi = zipfile.ZipInfo.from_file(path, arc)
    zi.compress_type = compress
    with open(path, "rb") as src, z.open(zi, "w", force_zip64=True) as dst:
        while True:
            b = src.read(CHUNK)
            if not b:
                break
            dst.write(b)
            meter.add(len(b), text)


def _add_tree(z, root, arc_root, started, meter=None, text=""):
    for d, dirs, files in os.walk(root):
        dirs.sort()
        for f in sorted(files):
            p = os.path.join(d, f)
            try:
                if started and os.path.getmtime(p) > started:   # дописывается прямо сейчас — в копию не берём
                    continue
                arc = os.path.join(arc_root, os.path.relpath(p, root)).replace(os.sep, "/")
                # .gz уже сжаты — без повторного сжатия
                _write(z, p, arc, zipfile.ZIP_STORED if f.endswith(".gz") else zipfile.ZIP_DEFLATED, meter, text)
            except OSError:
                pass   # файл удалили (ротация журнала, очистка сырых) — пропускаем


def estimate(parts):
    """Сколько байт пройдёт через копию — для шкалы: база дважды (копия и сжатие в архив), папки — по размеру."""
    dbsize = _fsize(config.DB_PATH) + _fsize(config.DB_PATH + "-wal")
    n = dbsize if parts == ["db"] else (2 * dbsize if "db" in parts else 0)
    if "raw" in parts:
        n += _dir_size(config.RAW_DIR)[0]
    if "logs" in parts:
        n += _dir_size(config.LOG_DIR)[0]
    return n + 1


def make(parts, on_step=None):
    """Собрать копию. Возвращает (временный путь, имя для скачивания, content-type). Файл удаляет вызывающий.
    on_step(сделано байт, всего байт, что идёт) — для шкалы."""
    parts = parse_parts(parts)
    now = config.now_msk()
    meter = Meter(estimate(parts), on_step) if on_step else None
    if parts == ["db"]:
        return db_snapshot(meter), "ozon_%s.db" % now.strftime("%Y-%m-%d"), "application/octet-stream"
    started = time.time()
    path = _tmp(".zip.part")
    snap = None
    try:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, allowZip64=True, compresslevel=6) as z:
            z.writestr("README.txt", _readme(parts, now.strftime("%Y-%m-%d %H:%M")).encode("utf-8"))
            if "db" in parts:
                snap = db_snapshot(meter)
                _write(z, snap, "ozon.db", zipfile.ZIP_DEFLATED, meter, "Сжимаю базу в архив")
                _remove(snap)
                snap = None
            if "settings" in parts:
                z.writestr("settings.json", _settings_text())
            if "shops" in parts:
                z.writestr("shops_public.json", json.dumps(shops_public(), ensure_ascii=False, indent=2))
            if "keys" in parts:
                z.writestr("shops.json", _shops_text())
            if "raw" in parts and os.path.isdir(config.RAW_DIR):
                _add_tree(z, config.RAW_DIR, "raw", started, meter, "Сырые ответы Ozon")
            if "logs" in parts and os.path.isdir(config.LOG_DIR):
                _add_tree(z, config.LOG_DIR, "logs", None, meter, "Журналы")   # журнал пишется всегда — берём как есть
    except Exception:
        if snap:
            _remove(snap)
        _remove(path)
        raise
    return path, "ozon_data_backup_%s.zip" % now.strftime("%Y-%m-%d_%H%M"), "application/zip"
