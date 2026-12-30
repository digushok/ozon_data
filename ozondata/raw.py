"""Сырые ответы Озона: сжатый JSON с датой и методом.

Файл: raw/{shop}/{api}/{method}/{YYYY-MM-DD}/{HHMMSS}_{n}.json.gz, внутри — запрос и ответ.
Если Озон поменяет поле, таблицы можно пересобрать из этих файлов.
"""
import gzip
import itertools
import json
import os
import re

from . import config, db

_seq = itertools.count(1)


def _slug(method):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", method.strip("/")) or "root"


def save(shop, api, method, request, response, http_status, run_id=None, *, json_bytes=None):
    now = config.now_utc()
    rel = os.path.join(shop, api, _slug(method), now.strftime("%Y-%m-%d"),
                       "%s_%06d.json.gz" % (now.strftime("%H%M%S"), next(_seq) % 1000000))
    path = os.path.join(config.RAW_DIR, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    body = {"shop": shop, "api": api, "method": method, "at": config.iso(now),
            "http_status": http_status, "request": request, "response": response}
    # HTTP уже разобрал JSON. Пишем его исходные байты прямо в gzip без повторной сериализации
    # всей страницы. Для ошибок, ZIP и текста сохраняем преобразованный ответ, как раньше.
    if json_bytes and isinstance(response, (dict, list)) and not (isinstance(response, dict) and "_text" in response):
        del body["response"]
        with gzip.open(path, "wb", compresslevel=6) as f:
            f.write(json.dumps(body, ensure_ascii=False).encode("utf-8")[:-1] + b',"response":')
            f.write(json_bytes)
            f.write(b"}")
    else:
        with gzip.open(path, "wt", encoding="utf-8", compresslevel=6) as f:
            json.dump(body, f, ensure_ascii=False)
    try:
        db.insert("raw_responses", {"shop": shop, "api": api, "method": method, "http_status": http_status,
                                    "file": rel.replace(os.sep, "/"), "run_id": run_id,
                                    "collected_at": config.iso(now)})
    except Exception:
        pass
    return rel


def load(rel):
    with gzip.open(os.path.join(config.RAW_DIR, rel), "rt", encoding="utf-8") as f:
        return json.load(f)


def iter_files(shop=None, method=None):
    """Все сохранённые ответы (для пересборки таблиц), по порядку времени."""
    q = "SELECT * FROM raw_responses WHERE 1=1"
    args = []
    if shop:
        q += " AND shop=?"
        args.append(shop)
    if method:
        q += " AND method=?"
        args.append(method)
    for r in db.stream(q + " ORDER BY id", args):
        try:
            yield r, load(r["file"])
        except OSError:
            continue
