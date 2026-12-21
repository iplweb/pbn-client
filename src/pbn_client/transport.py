"""HTTP transport layer for PBN API client."""

import logging
import random
import time
import warnings
from functools import partial
from urllib.parse import quote

import requests  # noqa: F401 — punkt podmiany w testach (requests.get/post)
from requests import ConnectionError
from requests.exceptions import JSONDecodeError as RequestsJSONDecodeError
from requests.exceptions import SSLError
from simplejson.errors import JSONDecodeError

from pbn_client.conf import settings as pbn_settings
from pbn_client.const import DEFAULT_BASE_URL
from pbn_client.exceptions import (
    AccessDeniedException,
    HttpException,
    NeedsPBNAuthorisationException,
    PBNValidationError,
    PraceSerwisoweException,
    RedirectNotAllowedException,
    ResourceLockedException,
)

from . import net
from .auth import OAuthMixin
from .pagination import PageableResource
from .reporting import ErrorReporter, default_reporter
from .utils import mask_user_token_in_text, smart_content

#: Ile znaków ``Location`` pokazujemy w wyjątku o przekierowaniu.
_MAX_LOCATION_IN_MESSAGE = 200

# Backwards-compatible patch point for applications/tests that used
# ``pbn_client.transport.rollbar``. It is a package-owned reporter proxy and
# does not import or require the Rollbar distribution.
rollbar = default_reporter

# Nagłówki, których WARTOŚCI nie wolno logować/wysyłać (uwierzytelniające lub
# identyfikujące). Dopasowanie po nazwie, case-insensitive.
_WRAZLIWE_NAGLOWKI = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-user-token",
        "x-app-token",
        "x-api-key",
    }
)


def _redact_headers(headers):
    """Zredaguj wartości wrażliwych nagłówków, zachowując resztę do diagnostyki.

    Zwraca kopię, w której wrażliwe nagłówki mają wartość ``"[REDACTED]"`` —
    Content-Type, X-Request-Id itp. zostają nietknięte (uwaga reviewera #5).
    """
    return {
        k: ("[REDACTED]" if k.lower() in _WRAZLIWE_NAGLOWKI else v)
        for k, v in headers.items()
    }


logger = logging.getLogger(__name__)


class PBNClientTransport:
    """Base transport class for PBN API communication."""

    def __init__(
        self,
        app_id,
        app_token,
        base_url,
        user_token=None,
        *,
        timeout=None,
        reporter: ErrorReporter | None = None,
        max_response_bytes=None,
        deadline=None,
        max_retries=None,
    ):
        self.app_id = app_id
        self.app_token = app_token

        self.base_url = base_url
        if self.base_url is None:
            self.base_url = DEFAULT_BASE_URL

        self.access_token = user_token
        self.timeout = (
            pbn_settings.PBN_CLIENT_HTTP_TIMEOUT
            if timeout is None
            else pbn_settings.parse_timeout(timeout)
        )
        self.reporter = default_reporter if reporter is None else reporter
        # Limity odporności na zepsuty/wrogi serwer (zob. ``pbn_client.net``).
        self.max_response_bytes = (
            pbn_settings.PBN_CLIENT_MAX_RESPONSE_BYTES
            if max_response_bytes is None
            else int(max_response_bytes)
        )
        self.deadline = (
            pbn_settings.PBN_CLIENT_REQUEST_DEADLINE
            if deadline is None
            else float(deadline)
        )
        self.max_retries = (
            pbn_settings.PBN_CLIENT_MAX_RETRIES
            if max_retries is None
            else int(max_retries)
        )


class RequestsTransport(OAuthMixin, PBNClientTransport):
    """HTTP transport implementation using requests library."""

    def _build_headers(self, headers=None):
        """Build headers for API request."""
        sent_headers = {"X-App-Id": self.app_id, "X-App-Token": self.app_token}
        if self.access_token:
            sent_headers["X-User-Token"] = self.access_token
        if headers is not None:
            sent_headers.update(headers)
        return sent_headers

    def _send(self, method, url, *, deadline=None, **kwargs):
        """Jedno zapytanie bez przekierowań, z limitem rozmiaru i czasu."""
        if deadline is None:
            deadline = net.deadline_from_now(self.deadline)
        return net.send(
            method,
            url,
            deadline=deadline,
            max_bytes=self.max_response_bytes,
            **kwargs,
        )

    def _make_get_request_with_retry(self, url, headers, max_retries=None):
        """GET z ponowieniem błędów SSL/połączenia.

        Liczba prób (``max_retries``) i łączny czas (``deadline`` transportu)
        są ograniczone — przy niedostępnym PBN wywołanie nie trwa dłużej niż
        ``deadline``, nawet gdy prób zostało więcej.
        """
        if max_retries is None:
            max_retries = self.max_retries
        max_retries = max(1, max_retries)
        deadline = net.deadline_from_now(self.deadline)
        retries = 0
        while True:
            try:
                return self._send(
                    "get",
                    self.base_url + url,
                    deadline=deadline,
                    headers=headers,
                    timeout=self.timeout,
                )
            except (SSLError, ConnectionError):
                retries += 1
                pause = random.randint(1, 5)
                if retries >= max_retries or net.remaining(deadline) <= pause:
                    raise
                time.sleep(pause)

    def _raise_if_redirect(self, ret, url):
        """3xx z PBN to błąd — nie podążamy za przekierowaniem (tokeny)."""
        if not net.is_redirect(ret):
            return
        location = str(ret.headers.get("Location", ""))[:_MAX_LOCATION_IN_MESSAGE]
        raise RedirectNotAllowedException(
            ret.status_code,
            url,
            f"PBN odpowiedział przekierowaniem HTTP {ret.status_code} "
            f"(Location: {location!r}). Klient PBN nie podąża za "
            "przekierowaniami, żeby nie wysłać tokenów pod inny adres.",
        )

    @staticmethod
    def _json_or_none(ret):
        try:
            return ret.json()
        except (RequestsJSONDecodeError, JSONDecodeError, ValueError):
            return None

    def _handle_403_response(self, ret, url, headers, fail_on_auth_missing):
        """Handle 403 response, attempting reauthorization if needed."""
        self._raise_if_needs_pbn_auth_text(ret, url)

        ret_json = self._json_or_none(ret)
        if isinstance(ret_json, dict):
            # Ta sama odpowiedź „podaj poprawny token” co w POST, tylko jako
            # JSON — wcześniej w GET dawała mylące AccessDeniedException.
            self._raise_if_needs_pbn_auth_json(ret_json, ret, url)

        if fail_on_auth_missing:
            raise AccessDeniedException(url, self._403_content(ret))

        if not isinstance(ret_json, dict):
            raise HttpException(ret.status_code, url, self._403_content(ret))

        if ret_json.get("message") in ["Access Denied", "Forbidden"]:
            raise AccessDeniedException(url, self._403_content(ret))

        if hasattr(self, "authorize"):
            auth_result = self.authorize(self.base_url, self.app_id, self.app_token)
            if not auth_result:
                return None
            return self.get(url, headers, fail_on_auth_missing=True)

        return ret

    def _parse_json_response(self, ret, url):
        """Parse JSON response with special handling for service maintenance."""
        try:
            return ret.json()
        except (RequestsJSONDecodeError, JSONDecodeError) as e:
            if ret.status_code == 200 and b"prace serwisowe" in ret.content:
                raise PraceSerwisoweException() from e
            raise e

    def get(self, url, headers=None, fail_on_auth_missing=False):
        sent_headers = self._build_headers(headers)
        ret = self._make_get_request_with_retry(url, sent_headers)
        self._raise_if_redirect(ret, url)

        if ret.status_code == 403:
            result = self._handle_403_response(ret, url, headers, fail_on_auth_missing)
            if result is None:
                return
            if result != ret:
                return result

        if ret.status_code >= 400:
            raise HttpException(ret.status_code, url, smart_content(ret.content))

        return self._parse_json_response(ret, url)

    def _ensure_access_token(self):
        """Ensure access token is available."""
        if not hasattr(self, "access_token"):
            return self.authorize(self.base_url, self.app_id, self.app_token)
        return True

    def _build_post_headers(self, headers=None):
        """Build headers for POST request."""
        sent_headers = {
            "X-App-Id": self.app_id,
            "X-App-Token": self.app_token,
            "X-User-Token": self.access_token,
        }
        if headers is not None:
            sent_headers.update(headers)
        return sent_headers

    def _get_request_method(self, delete):
        """Funkcja wysyłająca POST/DELETE: ``f(url, headers=, json=, timeout=)``.

        Aplikacje mogą ją podmienić (np. na własny bezpieczny klient HTTP);
        domyślna idzie przez :meth:`_send` — bez przekierowań, z limitami.
        """
        return partial(self._send, "delete" if delete else "post")

    @staticmethod
    def _403_content(ret):
        """Treść odpowiedzi 403 z zamaskowanym tokenem użytkownika."""
        return mask_user_token_in_text(smart_content(ret.content))

    def _raise_if_needs_pbn_auth_text(self, ret, url):
        """403 z gołym tekstem o nieważnym tokenie użytkownika.

        PBN zwraca tę odpowiedź raz jako JSON (obsługiwany niżej po
        ``description``), a raz jako ``text/plain`` — wtedy parsowanie JSON
        się wywraca i użytkownik dostaje niezrozumiały błąd zamiast prośby
        o ponowną autoryzację w PBN.
        """
        from pbn_client.const import NEEDS_PBN_AUTH_MSG

        content = self._403_content(ret)
        if isinstance(content, str) and content.lstrip().startswith(NEEDS_PBN_AUTH_MSG):
            raise NeedsPBNAuthorisationException(ret.status_code, url, content)

    def _parse_403_response(self, ret, url):
        """Parse 403 response JSON."""
        self._raise_if_needs_pbn_auth_text(ret, url)
        try:
            return ret.json()
        except BaseException as e:
            raise HttpException(
                ret.status_code,
                url,
                "Blad podczas odkodowywania JSON podczas odpowiedzi 403: "
                + self._403_content(ret),
            ) from e

    def _raise_if_needs_pbn_auth_json(self, ret_json, ret, url):
        """403 JSON ``Forbidden`` z opisem o nieważnym tokenie użytkownika."""
        from pbn_client.const import NEEDS_PBN_AUTH_MSG

        description = ret_json.get("description", "")
        if (
            ret_json.get("message") == "Forbidden"
            and isinstance(description, str)
            and description.startswith(NEEDS_PBN_AUTH_MSG)
        ):
            raise NeedsPBNAuthorisationException(
                ret.status_code, url, self._403_content(ret)
            )

    def _handle_403_access_denied(self, ret_json, ret, url):
        """Handle 403 Access Denied responses."""
        if not isinstance(ret_json, dict):
            raise HttpException(ret.status_code, url, self._403_content(ret))

        if ret_json.get("message") == "Access Denied":
            raise AccessDeniedException(url, self._403_content(ret))

        self._raise_if_needs_pbn_auth_json(ret_json, ret, url)

        if hasattr(self, "authorize"):
            self.authorize(self.base_url, self.app_id, self.app_token)

    def _check_error_response(self, ret, url):
        """Check and handle error responses."""
        if ret.status_code >= 400:
            # 423 = Locked (RFC 4918): blokada przejściowa, do ponowienia.
            # Semantykę niesie status, nie treść body — PBN zwraca raz gołe
            # "Locked", raz JSON-a. Nie raportujemy do Rollbara.
            if ret.status_code == 423:
                raise ResourceLockedException(
                    ret.status_code, url, smart_content(ret.content)
                )

            # Błąd walidacji PBN (details / lista z code) to błąd danych
            # użytkownika, NIE problem techniczny — nie raportujemy do Rollbara,
            # podnosimy dedykowany, samo-opisujący typ. Bramka: 4xx bez
            # 401/403/423 (5xx = awaria PBN warta Rollbara; 401/403 = autoryzacja;
            # 423 = blokada zasobu).
            if 400 <= ret.status_code < 500 and ret.status_code not in (
                401,
                403,
                423,
            ):
                validation_exc = PBNValidationError(
                    ret.status_code, url, smart_content(ret.content)
                )
                if validation_exc.user_messages():
                    logger.info("PBN validation rejected %s: %s", url, validation_exc)
                    raise validation_exc

            # Diagnostyka. Nagłówki mają zredagowane wartości uwierzytelniające
            # (#5). Surowe body zostaje TYLKO w lokalnym logu on-prem — przydaje
            # się przy „400 Bad Request" bez treści — ale NIE jest wysyłane do
            # Rollbara, bo może zawierać dane osobowe (PESEL, dane publikacji),
            # a Rollbar to kanał wynoszący dane poza instalację.
            redacted_headers = _redact_headers(dict(ret.headers))
            logger.error(
                "PBN %s on %s: headers=%r body_len=%d body=%r",
                ret.status_code,
                url,
                redacted_headers,
                len(ret.content),
                smart_content(ret.content)[:4000],
            )
            self.reporter.report_message(
                f"PBN {ret.status_code} on {url}",
                level="error" if ret.status_code >= 500 else "warning",
                extra_data={
                    "status_code": ret.status_code,
                    "url": url,
                    "headers": redacted_headers,
                    "body_len": len(ret.content),
                },
            )
            raise HttpException(ret.status_code, url, smart_content(ret.content))

    def post(self, url, headers=None, body=None, delete=False):
        if not self._ensure_access_token():
            return
        if not hasattr(self, "access_token"):
            return self.post(url, headers=headers, body=body, delete=delete)

        sent_headers = self._build_post_headers(headers)
        method = self._get_request_method(delete)
        ret = method(
            self.base_url + url,
            headers=sent_headers,
            json=body,
            timeout=self.timeout,
        )
        self._raise_if_redirect(ret, url)

        if ret.status_code == 403:
            ret_json = self._parse_403_response(ret, url)
            self._handle_403_access_denied(ret_json, ret, url)

        self._check_error_response(ret, url)

        try:
            return ret.json()
        except (RequestsJSONDecodeError, JSONDecodeError) as e:
            if ret.status_code == 200:
                if ret.content == b"":
                    return

                if b"prace serwisowe" in ret.content:
                    raise PraceSerwisoweException() from e

            raise e

    def delete(
        self,
        url,
        headers=None,
        body=None,
    ):
        return self.post(url, headers, body, delete=True)

    def _pages(self, method, url, headers=None, body=None, page_size=10, *args, **kw):
        # Stronicowanie zwraca rezultaty w taki sposób:
        # {'content': [{'mongoId': '5e709189878c28a04737dc6f',
        #               'status': 'ACTIVE',
        # ...
        #              'versionHash': '---'}]}],
        #  'first': True,
        #  'last': False,
        #  'number': 0,
        #  'numberOfElements': 10,
        #  'pageable': {'offset': 0,
        #               'pageNumber': 0,
        #               'pageSize': 10,
        #               'paged': True,
        #               'sort': {'sorted': False, 'unsorted': True},
        #               'unpaged': False},
        #  'size': 10,
        #  'sort': {'sorted': False, 'unsorted': True},
        #  'totalElements': 68577,
        #  'totalPages': 6858}

        chr = "?"
        if url.find("?") >= 0:
            chr = "&"

        url = url + f"{chr}size={page_size}"
        chr = "&"

        for elem in kw:
            url += chr + elem + "=" + quote(kw[elem])

        method_function = getattr(self, method)

        if method == "get":
            res = method_function(url, headers)
        elif method == "post":
            res = method_function(url, headers, body=body)
        else:
            raise NotImplementedError

        if "pageable" not in res:
            warnings.warn(
                f"PBNClient.{method}_page request for {url} with headers {headers} "
                f"did not return a paged resource, "
                f"maybe use PBNClient.{method} (without 'page') instead",
                RuntimeWarning,
                stacklevel=2,
            )
            return res
        return PageableResource(
            self, res, url=url, headers=headers, body=body, method=method
        )

    def get_pages(self, url, headers=None, page_size=10, *args, **kw):
        return self._pages(
            "get", *args, url=url, headers=headers, page_size=page_size, **kw
        )

    def post_pages(self, url, headers=None, body=None, page_size=10, *args, **kw):
        # Jak get_pages, ale methoda to post
        if body is None:
            body = kw

        return self._pages(
            "post",
            *args,
            url=url,
            headers=headers,
            body=body,
            page_size=page_size,
            **kw,
        )
