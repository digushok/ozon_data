"""HTTP к Озону: лимиты, повторы, сохранение сырых ответов.

- Seller API: не больше 50 запросов в секунду на один Client-Id (берём с запасом 20) и свои лимиты
  у некоторых методов (например /v1/analytics/data — раз в минуту).
- 429 и 5xx: повтор с экспоненциальной задержкой (2, 4, 8 … до 120 с); если Озон прислал
  Retry-After — ждём столько, сколько он просит.
- 401/403: не повторяем — это нет прав у ключа или нет подписки.
"""
import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.request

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


class RateLimiter:
    """Не чаще rate запросов в секунду в целом и не чаще min_interval для отдельных методов."""

    def __init__(self, rate=20.0, per_method=None):
        self.interval = 1.0 / rate
        self.per_method = dict(per_method or {})
        self.lock = threading.Lock()
        self.last = 0.0
        self.last_method = {}

    def wait(self, method, sleep=time.sleep):
        with self.lock:
            now = time.monotonic()
            t = max(now, self.last + self.interval)
            mi = self.per_method.get(method)
            if mi:
                t = max(t, self.last_method.get(method, -1e9) + mi)
            self.last = t
            if mi:
                self.last_method[method] = t
        delay = t - time.monotonic()
        if delay > 0:
            sleep(delay)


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
            sleep=time.sleep, opener=None, on_response=None, label=""):
    """Запрос с повторами. Возвращает (status, parsed_body, raw_bytes, headers)."""
    data = None
    hdrs = {"Accept": "application/json", "User-Agent": "ozon-data-collector"}
    hdrs.update(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    attempt = 0
    while True:
        attempt += 1
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        status, raw, rh, err = None, b"", {}, None
        try:
            if opener:
                resp = opener(req, timeout)
            else:
                resp = urllib.request.urlopen(req, timeout=timeout, context=_CTX)
            with resp:
                status, raw, rh = resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            status, raw, rh = e.code, e.read() or b"", dict(e.headers or {})
        except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError, OSError) as e:
            err = e
        parsed = _parse(raw) if status is not None else None
        if on_response and status is not None:
            on_response(status, parsed, raw, rh)
        retry_after = None
        if status is not None and status < 400:
            return status, parsed, raw, rh
        if status in (429, 500, 502, 503, 504) or err is not None:
            if attempt > retries:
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
