"""A real HTTP receiver on 127.0.0.1 for the page-sender wire tests.

An http.server in a daemon thread on an ephemeral port. Every request is recorded
(method, path, headers as received, raw body bytes) behind a lock; responses come from a
script of (status, headers, body) entries whose last entry repeats. No test here ever
reaches beyond loopback.
"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Receiver:
    def __init__(self, script: list[tuple[int, dict, bytes]] | None = None) -> None:
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self._script = list(script or [])
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:  # keep test output clean
                pass

            def _page(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                item = {
                    "method": self.command,
                    "path": self.path,
                    "headers": {k: v for k, v in self.headers.items()},
                    "body": self.rfile.read(length) if length else b"",
                }
                with outer._lock:
                    outer.requests.append(item)
                    if outer._script:
                        status, headers, body = outer._script[
                            min(len(outer.requests) - 1, len(outer._script) - 1)]
                    else:
                        status, headers, body = 200, {}, b"ok"
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            do_GET = do_POST = do_PUT = _page

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port: int = self._server.server_address[1]  # type: ignore[attr-defined]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "Receiver":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    def count(self) -> int:
        with self._lock:
            return len(self.requests)
