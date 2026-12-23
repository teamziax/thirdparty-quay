import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import pytest
from prometheus_client import CollectorRegistry, Counter, push_to_gateway

from util.metrics import prometheus


class _Gateway(BaseHTTPRequestHandler):
    status = 202
    received = []

    def do_PUT(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        _Gateway.received.append((self.path, self.headers["Content-Type"], body))
        self.send_response(_Gateway.status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def gateway():
    _Gateway.status = 202
    _Gateway.received = []
    server = HTTPServer(("127.0.0.1", 0), _Gateway)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:%d" % server.server_port
    server.shutdown()
    server.server_close()


def _registry():
    registry = CollectorRegistry()
    Counter("quay_test_pushes", "pushes", registry=registry).inc()
    return registry


def test_pushes_reuse_one_opener(gateway):
    with mock.patch.object(urllib.request, "build_opener", side_effect=AssertionError):
        for _ in range(2):
            push_to_gateway(
                gateway,
                job="quay",
                registry=_registry(),
                grouping_key={"pid": "1"},
                handler=prometheus._push_handler,
            )

    assert len(_Gateway.received) == 2
    path, content_type, body = _Gateway.received[0]
    assert path == "/metrics/job/quay/pid/1"
    assert content_type.startswith("text/plain")
    assert b"quay_test_pushes_total 1.0" in body


def test_a_refused_push_raises_what_the_pusher_catches(gateway):
    _Gateway.status = 500
    with pytest.raises(urllib.error.URLError):
        push_to_gateway(gateway, job="quay", registry=_registry(), handler=prometheus._push_handler)
