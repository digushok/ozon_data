"""HTTP к Озону: лимиты, повторы, сохранение сырых ответов.

- Seller API: не больше 50 запросов в секунду на один Client-Id (берём с запасом 20) и свои лимиты
  у некоторых методов (например /v1/analytics/data — раз в минуту).
- 429 и 5xx: повтор с экспоненциальной задержкой (2, 4, 8 … до 120 с); если Озон прислал
  Retry-After — ждём столько, сколько он просит.
- 401/403: не повторяем — это нет прав у ключа или нет подписки.
- Соединение с Озоном держится открытым (keep-alive, своё на каждый поток) и ответы приходят сжатыми (gzip):
  на слабом процессоре новое TLS-соединение на каждый запрос и несжатый JSON — основная потеря времени.
  Если задан прокси (HTTPS_PROXY), запросы идут обычным путём через urllib.
"""
from contextlib import contextmanager
import queue
import socket
import gzip
import http.client
import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.request
import zlib
from urllib.parse import urlsplit

log = logging.getLogger("ozondata.http")

try:
    import truststore
    _CTX = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
except Exception:  # pragma: no cover
    _CTX = ssl.create_default_context()


class ApiError(Exception):
    def __init__(self, status, message, method="", body=None):
        super().__init__("%s %s: %s" % (status, method, message))
        self.status = status
        self.message = message
        self.method = method
        self.body = body

    @property
    def no_access(self):
        return self.status in (401, 403)


class Stopped(BaseException):
    """Сбор остановлен кнопкой. BaseException — чтобы «except Exception» в сборщиках его не глотал."""


def stoppable(sleep, event):
    """Пауза, которую прерывает остановка сбора: event выставлен — Stopped (и до паузы, и во время неё).
    У функции есть .check() — проверка перед каждым запросом к Озону."""
    def check():
        if event.is_set():
            raise Stopped()

    def f(delay):
        check()
        if sleep is time.sleep:
            if event.wait(max(0.0, delay)):
                raise Stopped()
        else:
            sleep(delay)
            check()
    f.check = check
    return f


def check_stop(sleep):
    """Перед запросом: сбор остановлен — дальше не идём."""
    c = getattr(sleep, "check", None)
    if c:
        c()


class RateLimiter:
    """Не чаще rate запросов в секунду в целом и не чаще min_interval для отдельных методов."""

    def __init__(self, rate=20.0, per_method=None):
        self.interval = 1.0 / rate
        self.per_method = dict(per_method or {})
        self.lock = threading.Lock()
        self.last = 0.0
        self.last_method = {}

    def wait(self, method, sleep=time.sleep):
        """Сначала очередь метода (у редких методов — раз в минуту), потом общий поток запросов ключа.
        Ожидание медленного метода не держит общий поток: параллельные блоки в это время делают свои запросы
        (до 1.19.0 одна «Аналитика» с паузой 61 с задерживала все остальные запросы магазина)."""
        mi = self.per_method.get(method)
        if mi:
            with self.lock:
                now = time.monotonic()
                tm = max(now, self.last_method.get(method, -1e9) + mi)
                self.last_method[method] = tm
            delay = tm - time.monotonic()
            if delay > 0:
                sleep(delay)
        with self.lock:
            now = time.monotonic()
            t = max(now, self.last + self.interval)
            self.last = t
            if mi:     # интервал метода считается от настоящей отправки
                self.last_method[method] = max(self.last_method.get(method, t), t)
        delay = t - time.monotonic()
        if delay > 0:
            sleep(delay)


_pool = threading.local()
_NET_ERRORS = (http.client.HTTPException, ConnectionError, TimeoutError, ssl.SSLError, OSError)


def _direct(scheme, host):
    """Можно ли ходить своим соединением (нет прокси для этого адреса)."""
    try:
        return not urllib.request.getproxies().get(scheme) or urllib.request.proxy_bypass(host)
    except Exception:
        return False


def _decode(raw, headers):
    enc = (headers.get("Content-Encoding") or headers.get("content-encoding") or "").lower()
    if enc == "gzip":
        return gzip.decompress(raw)
    if enc == "deflate":
        return zlib.decompress(raw)
    return raw


def _keepalive(url, method, data, hdrs, timeout):
    """Запрос через постоянное соединение потока. → (status, raw, headers)."""
    u = urlsplit(url)
    key = (u.scheme, u.netloc)
    conns = getattr(_pool, "conns", None)
    if conns is None:
        conns = _pool.conns = {}
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    hdrs = dict(hdrs, **{"Accept-Encoding": "gzip", "Connection": "keep-alive"})
    for fresh in (False, True):
        stop = getattr(_pool, 'stop', None)
        if stop is not None and stop.is_set():
            raise Stopped()
        c = conns.get(key)
        reused = c is not None and not fresh
        if c is None or fresh:
            if c is not None:
                c.close()
            c = (http.client.HTTPSConnection(u.netloc, timeout=timeout, context=_CTX) if u.scheme == "https"
                 else http.client.HTTPConnection(u.netloc, timeout=timeout))
            conns[key] = c
        try:
            c.timeout = timeout
            if c.sock is not None:
                c.sock.settimeout(timeout)
            c.request(method, path, body=data, headers=hdrs)
            resp = c.getresponse()
            raw = resp.read()
            rh = dict(resp.getheaders())
            if resp.will_close:
                c.close()
                conns.pop(key, None)
            return resp.status, _decode(raw, rh), rh
        except _NET_ERRORS:
            c.close()
            conns.pop(key, None)
            if not reused:      # сервер закрыл простаивавшее соединение — один раз пробуем новое
                raise


@contextmanager
def interruptible_io(event, context=None):
    """Один сетевой поток на активный блок. Сеть не пишет ни в БД, ни в файлы.
    При остановке прерываем сокет. DNS/прокси могут завершиться позже, ответ отбрасываем.
    """
    # Сохраняем имя запуска и его блок для журналов и обработчиков запросов.
    name = threading.current_thread().name
    collector = getattr(context, "collector", None)
    tasks = queue.SimpleQueue()
    connections = {}
    worker = None

    def serve():
        _pool.conns = connections
        _pool.stop = event
        if context is not None:
            context.collector = collector
        try:
            while True:
                task = tasks.get()
                if task is None:
                    return
                fn, result = task
                if event.is_set():
                    return
                try:
                    result.put((True, fn()))
                except BaseException as exc:
                    result.put((False, exc))
                finally:
                    del fn, result, task
        finally:
            for conn in list(connections.values()):
                conn.close()

    def exchange(fn):
        nonlocal worker
        if event.is_set():
            raise Stopped()
        if worker is None:
            worker = threading.Thread(target=serve, name=name, daemon=True)
            worker.start()
        result = queue.SimpleQueue()
        tasks.put((fn, result))
        while not event.is_set():
            try:
                ok, item = result.get(timeout=.05)
            except queue.Empty:
                continue
            if event.is_set():
                break
            if ok:
                return item
            raise item
        raise Stopped()

    _pool.exchange = exchange
    try:
        yield
    finally:
        del _pool.exchange
        tasks.put(None)
        if event.is_set():
            for conn in list(connections.values()):
                sock = conn.sock
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
        elif worker is not None:
            worker.join()


def _exchange(fn):
    dispatch = getattr(_pool, "exchange", None)
    return dispatch(fn) if dispatch else fn()


def _open(req, timeout, opener):
    try:
        resp = opener(req, timeout) if opener else urllib.request.urlopen(req, timeout=timeout, context=_CTX)
        with resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read() or b"", dict(e.headers or {})


def _parse(raw):
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {"_text": raw.decode("utf-8", "replace")[:5000]}


def _message(body):
    if isinstance(body, dict):
        for k in ("message", "error", "_text", "detail"):
            if body.get(k):
                v = body[k]
                return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)[:500]
    return json.dumps(body, ensure_ascii=False)[:500] if body is not None else ""


def request(url, method="POST", headers=None, body=None, timeout=90, retries=6,
            sleep=time.sleep, opener=None, on_response=None, label="", retry_429=True):
    """Запрос с повторами. Возвращает (status, parsed_body, raw_bytes, headers)."""
    data = None
    hdrs = {"Accept": "application/json", "User-Agent": "ozon-data-collector"}
    hdrs.update(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    attempt = 0
    use_pool = opener is None and _direct(urlsplit(url).scheme, urlsplit(url).hostname or "")
    while True:
        check_stop(sleep)
        attempt += 1
        status, raw, rh, err = None, b"", {}, None
        if use_pool:
            try:
                status, raw, rh = _exchange(lambda: _keepalive(url, method, data, hdrs, timeout))
            except (_NET_ERRORS + (zlib.error,)) as e:
                err = e
                use_pool = False        # повтор — обычным путём, без постоянного соединения
        else:
            req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
            try:
                status, raw, rh = _exchange(lambda: _open(req, timeout, opener))
            except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError, OSError) as e:
                err = e
        check_stop(sleep)
        parsed = _parse(raw) if status is not None else None
        check_stop(sleep)
        if on_response and status is not None:
            on_response(status, parsed, raw, rh)
        retry_after = None
        if status is not None and status < 400:
            return status, parsed, raw, rh
        if status in (429, 500, 502, 503, 504) or err is not None:
            if attempt > retries or (status == 429 and not retry_429):
                if err is not None:
                    raise ApiError(0, "нет связи: %s" % err, label)
                raise ApiError(status, _message(parsed), label, parsed)
            ra = (rh or {}).get("Retry-After") or (rh or {}).get("retry-after")
            try:
                retry_after = float(ra) if ra else None
            except ValueError:
                retry_after = None
            delay = retry_after if retry_after is not None else min(120, 2 ** attempt)
            log.warning("%s: %s, повтор через %.0f с (попытка %d)", label,
                        status or err, delay, attempt)
            sleep(delay)
            continue
        raise ApiError(status, _message(parsed), label, parsed)
