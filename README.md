# pbn-client

[![CI](https://github.com/iplweb/pbn-client/actions/workflows/ci.yml/badge.svg)](https://github.com/iplweb/pbn-client/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

`pbn-client` is a framework-independent Python client for communication with
the Polish Bibliography Network (PBN) API. It provides HTTP authentication,
pagination, dictionary and publication endpoints, and institution-profile
statement operations.

The package does not depend on Django or an external error-reporting service.
Projects that persist downloaded PBN data in Django should use the companion
`django-pbn-client` package.

## Installation

```console
pip install pbn-client
```

Python 3.10 through 3.14 is supported.

## Basic usage

```python
from pbn_client import PBNClient, RequestsTransport

transport = RequestsTransport(
    app_id="application-id",
    app_token="application-token",
    base_url="https://pbn-micro-alpha.opi.org.pl",
    user_token="user-token",
    timeout=(30, 120),
)
client = PBNClient(transport)

languages = list(client.get_languages())
```

Credentials should normally be supplied explicitly. The interactive command
helpers also understand `PBN_CLIENT_APP_ID`, `PBN_CLIENT_APP_TOKEN`,
`PBN_CLIENT_BASE_URL`, `PBN_CLIENT_USER_TOKEN`, and
`PBN_CLIENT_HTTP_TIMEOUT`. A timeout may be a single number or a
`connect,read` pair.

## Network safety

The transport treats the server as untrusted input:

- Redirects are never followed. A 3xx response raises
  `RedirectNotAllowedException`, so `X-App-Token` and `X-User-Token` cannot
  leak to another host or over plain `http://` (`requests` strips only the
  `Authorization` header when the host changes).
- Response bodies are read as a stream and limited by `max_response_bytes`
  (default 256 MiB, counted after gzip/deflate decompression). A larger body
  raises `ResponseTooLargeException`.
- `timeout` limits only socket inactivity. `deadline` (default 600 s) limits
  the whole call, including GET retries and reading the body. It raises
  `DeadlineExceededException`, a subclass of `requests.Timeout`.
- GET retries connection and SSL errors up to `max_retries` times (default
  15), within the deadline.
- The user token that PBN echoes in 403 messages is masked in every
  exception and log line.

```python
transport = RequestsTransport(
    "application-id",
    "application-token",
    "https://pbn-micro-alpha.opi.org.pl",
    user_token="user-token",
    timeout=(10, 30),
    deadline=60,          # interactive web request: fail fast
    max_retries=2,
    max_response_bytes=64 * 1024 * 1024,
)
```

Environment defaults: `PBN_CLIENT_REQUEST_DEADLINE`,
`PBN_CLIENT_MAX_RETRIES`, `PBN_CLIENT_MAX_RESPONSE_BYTES`.

## Error reporting

The standalone default reporter is a no-op. An application can inject any
object implementing `ErrorReporter` when it constructs a transport:

```python
import rollbar

from pbn_client import RequestsTransport

transport = RequestsTransport(
    "application-id",
    "application-token",
    "https://pbn-micro-alpha.opi.org.pl",
    reporter=rollbar,
)
```

The reporter receives only scrubbed diagnostic metadata. Response bodies and
authentication header values are not sent to it. `LoggingReporter`,
`NullReporter`, and `set_default_reporter()` are also available for applications
that prefer a process-wide policy.

## Development

From the repository root:

```console
uv run --isolated pytest
uv run ruff check .
uv build
```

## License

`pbn-client` is released under the [MIT License](LICENSE).
