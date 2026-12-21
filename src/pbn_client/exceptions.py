"""Exceptions raised by the framework-independent PBN protocol client."""

import json

import requests

__all__ = [
    "AccessDeniedException",
    "AuthenticationConfigurationError",
    "AuthenticationResponseError",
    "CannotDeleteStatementsException",
    "CannotUploadPublicationFee",
    "DeadlineExceededException",
    "HttpException",
    "NeedsPBNAuthorisationException",
    "PBNValidationError",
    "PraceSerwisoweException",
    "PublicationDoesNotExistInInstitutionProfile",
    "PublicationNotFound",
    "RedirectNotAllowedException",
    "ResourceLockedException",
    "ResponseTooLargeException",
    "SciencistDoesNotExist",
    "ScientistDoesNotExist",
    "StatementsResendFailedException",
    "parse_pbn_validation_details",
]


class PraceSerwisoweException(Exception):
    def __str__(self):
        return "Po stronie PBN trwają prace serwisowe. Prosimy spróbować później. "


class CannotDeleteStatementsException(Exception):
    pass


class HttpException(Exception):
    def __init__(self, status_code, url, content):
        self.status_code = status_code
        self.url = url
        self.content = content
        try:
            self.json = json.loads(content[:4096])
        except (json.JSONDecodeError, ValueError, TypeError):
            self.json = None


class ResourceLockedException(HttpException):
    pass


class RedirectNotAllowedException(HttpException):
    """PBN odpowiedział przekierowaniem (3xx).

    Klient nie podąża za przekierowaniami: niesie w nagłówkach token
    aplikacji i token użytkownika, a ``requests`` przy zmianie hosta zdejmuje
    tylko ``Authorization`` — tokeny poszłyby do obcego serwera (albo
    otwartym tekstem przy przekierowaniu na ``http://``).
    """


class ResponseTooLargeException(requests.exceptions.RequestException):
    """Odpowiedź PBN przekroczyła limit rozmiaru (liczony po rozpakowaniu)."""


class DeadlineExceededException(requests.exceptions.Timeout):
    """Wywołanie PBN przekroczyło całkowity limit czasu (``deadline``)."""


class PublicationNotFound(HttpException):
    """PBN explicitly reported the publication does not exist.

    Raised only when PBN answers HTTP 422 with the marker
    ``"was not exists!"`` in the response body (original PBN spelling).
    A plain HTTP 404 is NOT mapped to this exception — it may be
    transient and propagates as a regular ``HttpException``.
    """


class AccessDeniedException(Exception):
    def __init__(self, url, content):
        self.url = url
        self.content = content


class ScientistDoesNotExist(Exception):
    """The requested scientist does not exist in PBN."""


#: Backward-compatibility alias for the misspelled 0.1.x name.
SciencistDoesNotExist = ScientistDoesNotExist


class AuthenticationConfigurationError(Exception):
    pass


class AuthenticationResponseError(Exception):
    pass


class NeedsPBNAuthorisationException(HttpException):
    pass


class CannotUploadPublicationFee(ValueError):
    """PBN rejected a fee because the publication has no fee obligation."""


class PublicationDoesNotExistInInstitutionProfile(ValueError):
    """The publication is missing from the PBN institution profile."""


class StatementsResendFailedException(Exception):
    """Statement synchronization failed after exhausting its retry policy."""

    def __init__(self, correlation_id, pbn_uid, last_error):
        self.correlation_id = correlation_id
        self.pbn_uid = pbn_uid
        self.last_error = last_error
        super().__init__(
            f"Synchronizacja oświadczeń dla pracy o identyfikatorze "
            f"{correlation_id} (PBN UID={pbn_uid}) nie powiodła się po "
            f"wyczerpaniu prób: {last_error}"
        )

    @property
    def publication_pk(self):
        """Backward-compatibility alias for :attr:`correlation_id` (0.1.x)."""
        return self.correlation_id


def parse_pbn_validation_details(parsed_json):
    """Return deduplicated PBN validation messages or ``None``.

    Recognizes both the object-shaped ``details`` response and the list-shaped
    response containing ``message``, ``description`` or ``code`` fields.
    Hostile values are converted to strings and malformed elements are skipped.
    """

    def _coerce(value):
        if isinstance(value, (list, tuple)):
            return ", ".join(str(item) for item in value)
        return str(value)

    messages = []
    if isinstance(parsed_json, dict):
        details = parsed_json.get("details")
        if isinstance(details, dict) and details:
            messages = [_coerce(value) for value in details.values()]
    elif isinstance(parsed_json, list) and parsed_json:
        for element in parsed_json:
            if not isinstance(element, dict):
                continue
            text = (
                element.get("message")
                or element.get("description")
                or element.get("code")
            )
            if text:
                messages.append(_coerce(text))

    if not messages:
        return None
    return list(dict.fromkeys(messages))


class PBNValidationError(HttpException):
    """PBN rejected user data with a validation response.

    ``__str__`` intentionally remains the inherited ``HttpException`` form:
    consumers that parse the original exception tuple rely on the raw
    response body remaining available.
    """

    def __init__(self, status_code, url, content):
        super().__init__(status_code, url, content)
        self.messages = parse_pbn_validation_details(self.json) or []

    def user_messages(self):
        """Return deduplicated messages suitable for display to a user."""

        return self.messages
