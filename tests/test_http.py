"""Постоянное соединение и сжатие ответов — на локальном сервере."""
import gzip
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from ozondata import http


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    ports = []
    n = 0

    def do_POST(self):
        H.n += 1
        H.ports.append(self.client_address[1])
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if H.n == 2:            # один раз «перегружен»
            body = b'{"message":"too many"}'
            self.send_response(429)
            self.send_header("Retry-After", "0")
        else:
            body = json.dumps({"n": H.n, "gz": self.headers.get("Accept-Encoding")}).encode()
            body = gzip.compress(body)
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class KeepAliveTest(unittest.TestCase):
    def test_reuse_and_gzip(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d/x" % srv.server_address[1]
        try:
            with mock.patch.dict("os.environ", {"no_proxy": "*", "NO_PROXY": "*"}):
                for _ in range(3):
                    st, body, _, _ = http.request(url, body={"a": 1}, sleep=lambda s: None)
                    self.assertEqual(st, 200)
                    self.assertEqual(body["gz"], "gzip")
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(H.n, 4)                 # 3 ответа + один 429 с повтором
        self.assertEqual(len(set(H.ports)), 1)   # всё по одному соединению
