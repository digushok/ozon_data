"""Журнал в файл logs/app.log с ротацией (5 файлов по 5 МБ) и в консоль (видно в OMV → Compose → Logs)."""
import logging
import logging.handlers
import os

from . import config

_done = False


def setup(level=logging.INFO):
    global _done
    if _done:
        return
    config.ensure_dirs()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(level)
    fh = logging.handlers.RotatingFileHandler(os.path.join(config.LOG_DIR, "app.log"), maxBytes=5 * 1024 * 1024,
                                              backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(sh)
    _done = True


def tail(lines=300):
    path = os.path.join(config.LOG_DIR, "app.log")
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))
            data = f.read().decode("utf-8", "replace")
        return data.splitlines()[-lines:]
    except OSError:
        return []
