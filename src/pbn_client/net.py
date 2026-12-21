"""Pojedyncze zapytanie HTTP do PBN: bez przekierowań, z limitem rozmiaru i czasu.

Po drugiej stronie jest serwer, któremu ufamy tylko częściowo — może być
zepsuty (awaria, źle skonfigurowane przekierowanie, strona „prace serwisowe”
w innej domenie). Dlatego każde zapytanie klienta:

* nie podąża za przekierowaniami (``allow_redirects=False``) — nagłówki
  ``X-App-Token``/``X-User-Token`` nie wyjdą do innego hosta ani po ``http``;
  3xx obsługuje wywołujący (zob. :func:`is_redirect`);
* czyta body strumieniowo z limitem bajtów PO rozpakowaniu (bomba gzip);
* ma termin całego wywołania — ``timeout`` z ``requests`` ogranicza tylko
  bezczynność gniazda, więc serwer dosyłający po bajcie trzymałby proces
  bez końca. Strażnik czasu zamyka gniazdo odpowiedzi, gdy termin minie.

Faza nagłówków odpowiedzi jest ograniczona tylko limitem bezczynności (przyciętym
do pozostałego czasu) i limitami nagłówków ``http.client``.
"""

import socket
import threading
import time

import requests

from .exceptions import DeadlineExceededException, ResponseTooLargeException

#: Rozmiar porcji przy czytaniu body.
_CHUNK = 64 * 1024


def deadline_from_now(seconds):
    """Termin (``time.monotonic``) za ``seconds`` sekund."""
    return time.monotonic() + float(seconds)


def remaining(deadline):
    """Ile sekund zostało do terminu (może być ujemne)."""
    return deadline - time.monotonic()


def clip_timeout(timeout, left):
    """Przytnij ``timeout`` z ``requests`` do pozostałego czasu ``left``.

    Krotka ``(połączenie, odczyt)`` zostaje krotką, liczba — liczbą.
    """
    if isinstance(timeout, (tuple, list)):
        return tuple(left if t is None else min(float(t), left) for t in timeout)
    if timeout is None:
        return left
    return min(float(timeout), left)


def is_redirect(response):
    """Czy odpowiedź jest przekierowaniem (3xx)."""
    status = getattr(response, "status_code", None)
    return isinstance(status, int) and 300 <= status < 400


def _response_socket(response):
    """Gniazdo pod odpowiedzią ``requests`` (urllib3 1.x i 2.x) albo ``None``."""
    raw = getattr(response, "raw", None)
    connection = getattr(raw, "connection", None) or getattr(raw, "_connection", None)
    sock = getattr(connection, "sock", None)
    if sock is not None:
        return sock
    # Odpowiedź z ``Connection: close`` (albo HTTP/1.0): ``http.client``
    # odpina gniazdo od połączenia, zostaje ono tylko pod plikiem odpowiedzi
    # (``HTTPResponse.fp`` → ``BufferedReader`` → ``SocketIO._sock``).
    fp = getattr(getattr(raw, "_fp", None), "fp", None)
    return getattr(getattr(fp, "raw", None), "_sock", None)


def _check_declared_size(response, max_bytes):
    declared = response.headers.get("Content-Length")
    if declared is None:
        return
    try:
        too_big = int(declared) > max_bytes
    except ValueError:
        return  # nagłówek śmieciowy — bajty i tak liczymy przy odczycie
    if too_big:
        response.close()
        raise ResponseTooLargeException(
            f"Odpowiedź PBN jest za duża (Content-Length {declared} > {max_bytes} B)."
        )


def read_body(response, *, deadline, max_bytes):
    """Wczytaj body odpowiedzi ``stream=True`` z limitem rozmiaru i terminem.

    Materializuje ``response._content``, więc ``.content``/``.json()`` działają
    potem jak zwykle. Rzuca :class:`ResponseTooLargeException` albo
    :class:`DeadlineExceededException` (i zamyka odpowiedź).
    """
    _check_declared_size(response, max_bytes)

    if getattr(response, "raw", True) is None and isinstance(
        getattr(response, "_content", None), bytes
    ):
        # Odpowiedź z już wczytanym body (zbudowana przez adapter lub
        # w testach) — sprawdzamy tylko rozmiar.
        if len(response._content) > max_bytes:
            raise ResponseTooLargeException(
                f"Odpowiedź PBN jest za duża (ponad {max_bytes} B)."
            )
        return response._content

    sock = _response_socket(response)
    timer = None
    if sock is not None:

        def _interrupt():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # gniazdo już zamknięte — nie ma czego przerywać

        timer = threading.Timer(max(0.0, remaining(deadline)), _interrupt)
        timer.daemon = True
        timer.start()

    buffer = bytearray()
    try:
        for chunk in response.iter_content(_CHUNK):
            buffer += chunk
            if len(buffer) > max_bytes:
                response.close()
                raise ResponseTooLargeException(
                    f"Odpowiedź PBN jest za duża (ponad {max_bytes} B po rozpakowaniu)."
                )
            if remaining(deadline) <= 0:
                response.close()
                raise DeadlineExceededException(
                    "PBN przesyłał odpowiedź dłużej niż pozwala limit czasu."
                )
    except (requests.exceptions.RequestException, OSError) as e:
        if isinstance(e, (ResponseTooLargeException, DeadlineExceededException)):
            raise
        response.close()
        if remaining(deadline) <= 0:
            raise DeadlineExceededException(
                "PBN przesyłał odpowiedź dłużej niż pozwala limit czasu."
            ) from e
        raise
    finally:
        if timer is not None:
            timer.cancel()

    response._content = bytes(buffer)
    response._content_consumed = True
    return response._content


def send(method, url, *, deadline, max_bytes, timeout=None, **kwargs):
    """Wyślij jedno zapytanie (``method``: get/post/delete) bez przekierowań.

    Funkcja ``requests.<method>`` jest pobierana w chwili wywołania, więc
    podmiany typu ``monkeypatch.setattr("pbn_client.transport.requests.get", …)``
    nadal działają. Body czytamy z limitami tylko dla prawdziwego
    ``requests.Response`` — atrapy z testów mają już gotowe ``content``.
    """
    left = remaining(deadline)
    if left <= 0:
        raise DeadlineExceededException(
            "Przekroczono całkowity limit czasu wywołania PBN."
        )
    response = getattr(requests, method)(
        url,
        timeout=clip_timeout(timeout, left),
        allow_redirects=False,
        stream=True,
        **kwargs,
    )
    if isinstance(response, requests.Response):
        read_body(response, deadline=deadline, max_bytes=max_bytes)
    return response
