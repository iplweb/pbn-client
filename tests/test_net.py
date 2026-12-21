"""Odporność transportu na zepsuty albo wrogi serwer PBN.

Testy idą przez prawdziwy ``requests`` do lokalnych serwerów HTTP — sprawdzają
zachowanie biblioteki, nie atrapy.
"""

import gzip
import http.server
import json
import threading
import time

import pytest
import requests

from pbn_client import net
from pbn_client.auth import OAuthMixin
from pbn_client.exceptions import (
    AuthenticationResponseError,
    DeadlineExceededException,
    RedirectNotAllowedException,
    ResponseTooLargeException,
)
from pbn_client.transport import RequestsTransport


class _Recorder(http.server.BaseHTTPRequestHandler):
    """Drugi host: zapisuje, co do niego doszło."""

    seen = []

    def log_message(self, *args):
        pass

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        type(self).seen.append(
            {"headers": dict(self.headers), "body": self.rfile.read(length)}
        )
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    do_GET = do_POST = do_DELETE = _record


def _serve(handler, host="127.0.0.1"):
    server = http.server.ThreadingHTTPServer((host, 0), handler)
    server.daemon_threads = True
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    return server


@pytest.fixture
def recorder():
    _Recorder.seen = []
    server = _serve(_Recorder, host="127.0.0.2")
    yield server
    server.shutdown()


@pytest.fixture
def redirecting(recorder):
    target = f"http://127.0.0.2:{recorder.server_port}/przejete"

    class Redirect(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _redirect(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            self.send_response(int(self.path.rsplit("/", 1)[-1]))
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = do_DELETE = _redirect

    server = _serve(Redirect)
    yield server
    server.shutdown()


def _transport(server, **kw):
    return RequestsTransport(
        "app",
        "SEKRET-APP",
        f"http://127.0.0.1:{server.server_port}",
        "SEKRET-USER",
        **kw,
    )


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_get_nie_podaza_za_przekierowaniem(redirecting, status):
    with pytest.raises(RedirectNotAllowedException) as ei:
        _transport(redirecting).get(f"/api/v1/x/{status}")
    assert ei.value.status_code == status
    assert _Recorder.seen == []


@pytest.mark.parametrize("status", [302, 307])
@pytest.mark.parametrize("delete", [False, True])
def test_post_i_delete_nie_podazaja_za_przekierowaniem(redirecting, status, delete):
    with pytest.raises(RedirectNotAllowedException):
        _transport(redirecting).post(
            f"/api/v1/x/{status}", body={"pesel": "dane"}, delete=delete
        )
    assert _Recorder.seen == []


def test_wymiana_ott_nie_podaza_za_przekierowaniem(recorder):
    class Redirect(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(307)
            self.send_header(
                "Location", f"http://127.0.0.2:{recorder.server_port}/token"
            )
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = _serve(Redirect)
    try:
        with pytest.raises(AuthenticationResponseError):
            OAuthMixin.get_user_token(
                f"http://127.0.0.1:{server.server_port}", "app", "SEKRET-APP", "ott"
            )
    finally:
        server.shutdown()
    assert _Recorder.seen == []


def _body_server(body, *, gzipped=False, declared=True):
    class Body(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            payload = gzip.compress(body) if gzipped else body
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if gzipped:
                self.send_header("Content-Encoding", "gzip")
            if declared:
                self.send_header("Content-Length", str(len(payload)))
            else:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)

    return _serve(Body)


@pytest.mark.parametrize("declared", [True, False])
def test_za_duza_odpowiedz(declared):
    server = _body_server(b"[" + b"1," * 50_000 + b"1]", declared=declared)
    try:
        with pytest.raises(ResponseTooLargeException):
            _transport(server, max_response_bytes=10_000).get("/api/v1/x")
    finally:
        server.shutdown()


def test_bomba_gzip_liczona_po_rozpakowaniu():
    # ~10 MB zer po rozpakowaniu, kilka KB w sieci.
    server = _body_server(b'"' + b"0" * 10_000_000 + b'"', gzipped=True)
    try:
        with pytest.raises(ResponseTooLargeException):
            _transport(server, max_response_bytes=1_000_000).get("/api/v1/x")
    finally:
        server.shutdown()


def test_odpowiedz_w_limicie_dziala_normalnie():
    data = {"content": list(range(1000))}
    server = _body_server(json.dumps(data).encode(), gzipped=True)
    try:
        assert _transport(server, max_response_bytes=1_000_000).get("/x") == data
    finally:
        server.shutdown()


@pytest.mark.parametrize("protocol", ["HTTP/1.0", "HTTP/1.1"])
def test_powolne_body_przerywa_termin_calego_wywolania(protocol):
    stop = threading.Event()

    class Drip(http.server.BaseHTTPRequestHandler):
        protocol_version = protocol

        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "1000000")
            self.end_headers()
            # Po bajcie co 0,2 s — nigdy nie przekracza limitu bezczynności.
            while not stop.is_set():
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.2)

    server = _serve(Drip)
    start = time.monotonic()
    try:
        with pytest.raises(DeadlineExceededException):
            _transport(server, timeout=(5, 5), deadline=1.5).get("/x")
    finally:
        stop.set()
        server.shutdown()
    assert time.monotonic() - start < 5


def test_ponowienia_get_ograniczone_terminem(monkeypatch):
    calls = []

    def refuse(*args, **kwargs):
        calls.append(kwargs["timeout"])
        raise requests.ConnectionError("PBN nie odpowiada")

    monkeypatch.setattr("pbn_client.transport.requests.get", refuse)
    monkeypatch.setattr("pbn_client.transport.random.randint", lambda a, b: 1)
    sleeps = []
    monkeypatch.setattr("pbn_client.transport.time.sleep", sleeps.append)

    transport = RequestsTransport(
        "app", "tok", "https://pbn.example", deadline=0.5, max_retries=15
    )
    with pytest.raises(requests.ConnectionError):
        transport.get("/x")
    # Pauza 1 s nie mieści się w terminie 0,5 s — bez ponawiania.
    assert len(calls) == 1
    assert sleeps == []


def test_ponowienia_get_ograniczone_liczba_prob(monkeypatch):
    calls = []

    def refuse(*args, **kwargs):
        calls.append(1)
        raise requests.ConnectionError("PBN nie odpowiada")

    monkeypatch.setattr("pbn_client.transport.requests.get", refuse)
    monkeypatch.setattr("pbn_client.transport.time.sleep", lambda s: None)

    transport = RequestsTransport("app", "tok", "https://pbn.example", max_retries=3)
    with pytest.raises(requests.ConnectionError):
        transport.get("/x")
    assert len(calls) == 3


def test_timeout_przyciety_do_pozostalego_czasu():
    assert net.clip_timeout((30, 120), 10) == (10, 10)
    assert net.clip_timeout((2, 7), 10) == (2.0, 7.0)
    assert net.clip_timeout(30, 4) == 4
    assert net.clip_timeout(None, 4) == 4


def test_odpowiedz_z_gotowym_body_sprawdza_tylko_rozmiar():
    response = requests.Response()
    response.status_code = 200
    response._content = b'{"a": 1}'
    deadline = net.deadline_from_now(5)
    assert net.read_body(response, deadline=deadline, max_bytes=100) == b'{"a": 1}'
    with pytest.raises(ResponseTooLargeException):
        net.read_body(response, deadline=deadline, max_bytes=3)
