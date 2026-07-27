"""Shared HTTP machinery for built-in providers.

Centralises the SSRF-hardened, size-capped streaming download that
bing.py and json_api.py both need.  Keeps the per-provider modules small
and ensures the security/limits rules are defined once and consistently
applied.

Security guardrails (non-negotiable):

- HTTPS only for both metadata and image URLs.
- SSRF defense: before each request (and on every redirect hop), resolve
  the hostname and reject private, loopback, link-local, and reserved
  ranges (``ipaddress`` module: ``is_private``, ``is_loopback``,
  ``is_link_local``, ``is_reserved``, plus IPv4-mapped IPv6).
- Redirect cap (5) and per-hop HTTPS + SSRF re-checks.
- Streaming download with 50 MiB cap to bound memory/disk.
- Per-request timeout.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from trinity.providers import ProviderError

_MAX_IMAGE_BYTES = 50 * 1024 * 1024
_MAX_METADATA_BYTES = 5 * 1024 * 1024
_MAX_REDIRECTS = 5
_MAX_HEADERS = 32
_MAX_HEADER_VALUE_LEN = 1024
_MAX_PARAMS = 32
_MAX_PARAM_VALUE_LEN = 1024


class SSRFError(ProviderError):
    """Raised when an HTTP request would target a private/reserved address."""


def _check_scheme(url: str) -> None:
    """Refuse anything that isn't http(s); we then reject http below."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SSRFError(f"URL scheme {parsed.scheme!r} not allowed; use http(s)")


def _require_https(url: str) -> None:
    """Refuse http:// for both metadata and image URLs.

    Plain http is rejected to prevent MITM tampering of the metadata
    response (which would let an attacker redirect the image URL to an
    internal address).
    """
    if urlparse(url).scheme != "https":
        raise SSRFError(f"only https:// URLs are allowed; got {url!r}")


def _is_safe_address(addr: str) -> bool:
    """Return True if ``addr`` is safe to connect to (public, not loopback)."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return False
    # Reject IPv4-mapped IPv6 (::ffff:10.0.0.1 etc.) that map to private
    # IPv4 ranges — ``ip.is_private`` already catches this in py3.12+,
    # but we belt-and-brace it.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return _is_safe_address(ip.ipv4_mapped.compressed)
    return True


def _resolve_safely(host: str) -> str:
    """Resolve ``host`` and assert *every* returned IP is safe.

    If *any* resolved address is private, loopback, link-local, reserved,
    multicast, or unspecified, the hostname is rejected.  This prevents
    DNS rebinding attacks where a hostname resolves to both a public and
    a private address — the HTTP client may connect to the private one.

    Returns the first safe IP.  Raises ``SSRFError`` if any address is
    unsafe or resolution fails.
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise SSRFError(f"DNS resolution failed for {host!r}: {exc}") from exc
    if not infos:
        raise SSRFError(f"DNS resolution returned no addresses for {host!r}")
    unsafe: list[str] = []
    first_safe: str | None = None
    for info in infos:
        addr = info[4][0]
        if not isinstance(addr, str):
            continue
        if not _is_safe_address(addr):
            unsafe.append(addr)
        elif first_safe is None:
            first_safe = addr
    if unsafe:
        raise SSRFError(
            f"host {host!r} resolves to unsafe address(es): {', '.join(unsafe)}"
        )
    if first_safe is None:
        raise SSRFError(f"host {host!r} resolved no usable addresses")
    return first_safe


# Module-level hook for the DNS-resolution function.  Production
# uses the real ``_resolve_safely``; tests can monkey-patch this to
# return the hostname unchanged (respx mocks by hostname).
_resolve_safely_hook = _resolve_safely


# Headers that carry a credential. They are legitimate on the metadata
# request the user configured (NASA APOD wants an API key), but must not
# follow to the *image* request: that URL comes out of the metadata
# document, so whoever controls the metadata endpoint — or anyone who
# has tampered with it — chooses where the credential is sent.
_CREDENTIAL_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "x-api-key",
        "api-key",
        "x-auth-token",
        "x-access-token",
        "x-goog-api-key",
        "x-amz-security-token",
    }
)


def _sanitise_headers(
    headers: dict[str, str], *, drop_credentials: bool = False
) -> dict[str, str]:
    """Cap header count and value length.

    Prevents the user from injecting unbounded header data via the config
    file.  With ``drop_credentials`` the known credential-bearing headers
    are removed as well — see :data:`_CREDENTIAL_HEADERS`.
    """
    out: dict[str, str] = {}
    for k, v in headers.items():
        if len(out) >= _MAX_HEADERS:
            break
        if not isinstance(v, str) or len(v) > _MAX_HEADER_VALUE_LEN:
            continue
        if drop_credentials and k.strip().lower() in _CREDENTIAL_HEADERS:
            continue
        out[k] = v
    return out


def _sanitise_params(params: dict[str, str]) -> dict[str, str]:
    """Cap param count and value length."""
    out: dict[str, str] = {}
    for k, v in params.items():
        if len(out) >= _MAX_PARAMS:
            break
        if not isinstance(v, str) or len(v) > _MAX_PARAM_VALUE_LEN:
            continue
        out[k] = v
    return out


def _validate_hop(url: str) -> None:
    """Scheme + HTTPS + SSRF pre-flight for one request target.

    SSRF pre-flight: resolve the hostname and reject private /
    loopback / link-local / reserved addresses *before* connecting.
    We do NOT pin the IP into the URL — that would break TLS SNI
    (the server can't present the right cert for a literal IP, and
    many CDNs reject the handshake outright with
    ``TLSV1_ALERT_INTERNAL_ERROR``).  The pre-flight check still
    defeats the common SSRF vectors (user config pointing at
    ``127.0.0.1``, ``localhost``, ``169.254.169.254``, ...);
    DNS-rebinding between the check and the connect is a
    millisecond window we accept as a trade-off for working TLS.
    """
    _check_scheme(url)
    _require_https(url)
    _resolve_safely_hook(urlparse(url).hostname or "")


def _read_capped(resp: httpx.Response, *, max_bytes: int, what: str) -> bytes:
    """Read a response body, aborting once ``max_bytes`` is exceeded.

    The caps used to be checked against ``resp.content``, i.e. *after*
    httpx had already buffered the whole body into memory. A server that
    omits ``Content-Length`` (any chunked response) could therefore
    allocate without bound inside the hourly timer, whatever the
    documented 5 MiB / 50 MiB limits said.

    Reading incrementally and bailing at the threshold makes the cap
    mean what the docstring, the provider modules and the README all
    claim it means.
    """
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_bytes():
        total += len(chunk)
        if total > max_bytes:
            resp.close()
            raise ProviderError(f"{what} exceeds the {max_bytes}-byte cap")
        chunks.append(chunk)
    return b"".join(chunks)


@contextmanager
def _stream_validated(
    client: httpx.Client,
    url: str,
    *,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> Iterator[httpx.Response]:
    """Stream ``url``, re-validating scheme + HTTPS + SSRF on every hop.

    Shared by the metadata and image fetchers so the security rules are
    defined once.  ``params`` are only sent on the initial request;
    redirect targets already encode the query they want.

    The response is yielded *unread* so the caller can enforce a size
    cap while consuming it — see :func:`_read_capped`.
    """
    _validate_hop(url)

    with client.stream(
        "GET", url, params=params, headers=headers, follow_redirects=False
    ) as resp:
        current = resp
        stack: list[Any] = []
        try:
            # Manual redirect loop so each hop is re-validated.
            hops = 0
            while current.is_redirect and hops < _MAX_REDIRECTS:
                location = current.headers.get("location", "")
                if not location:
                    raise ProviderError("redirect with no Location header")
                next_url = urljoin(url, location)
                _validate_hop(next_url)
                ctx = client.stream(
                    "GET", next_url, headers=headers, follow_redirects=False
                )
                stack.append(ctx)
                current = ctx.__enter__()
                hops += 1
            if current.is_redirect:
                raise ProviderError(
                    f"redirect cap ({_MAX_REDIRECTS}) exceeded for {url}"
                )
            yield current
        finally:
            for ctx in reversed(stack):
                ctx.__exit__(None, None, None)


def fetch_metadata_bytes(
    url: str,
    *,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> bytes:
    """Fetch a small metadata document (JSON, RSS/Atom XML, ...) from ``url``.

    HTTPS only, SSRF-checked, size-capped at 5 MiB.  Returns the raw
    body bytes.  Raises ``ProviderError`` on any failure.
    """
    clean_params = _sanitise_params(params or {})
    clean_headers = _sanitise_headers(headers or {})

    with httpx.Client(timeout=timeout) as client:
        with _stream_validated(
            client, url, params=clean_params, headers=clean_headers
        ) as resp:
            if resp.status_code >= 400:
                raise ProviderError(
                    f"metadata request returned HTTP {resp.status_code}: {url}"
                )
            return _read_capped(
                resp, max_bytes=_MAX_METADATA_BYTES, what="metadata response"
            )


def fetch_metadata_json(
    url: str,
    *,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> Any:
    """Fetch a JSON metadata response from ``url``.

    HTTPS only, SSRF-checked, size-capped at 5 MiB.  Returns the
    parsed JSON.  Raises ``ProviderError`` on any failure.
    """
    import json

    content = fetch_metadata_bytes(url, params=params, headers=headers, timeout=timeout)
    try:
        # json.loads on bytes auto-detects UTF-8/16/32 per RFC 8259.
        return json.loads(content)
    except ValueError as exc:
        raise ProviderError(f"metadata response is not valid JSON: {exc}") from exc


def download_image(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    max_bytes: int = _MAX_IMAGE_BYTES,
) -> tuple[bytes, str]:
    """Download an image from ``url`` with size cap and SSRF defense.

    Returns ``(bytes, content_type)``.  ``content_type`` defaults to
    ``image/jpeg`` if the server doesn't send one.  Raises
    ``ProviderError`` on any failure.

    Credential-bearing headers are stripped: the image URL is chosen by
    the metadata document, so forwarding an API key here would hand it
    to whatever host that document names.
    """
    clean_headers = _sanitise_headers(headers or {}, drop_credentials=True)

    with httpx.Client(timeout=timeout) as client:
        with _stream_validated(client, url, headers=clean_headers) as resp:
            if resp.status_code >= 400:
                raise ProviderError(
                    f"image request returned HTTP {resp.status_code}: {url}"
                )
            # Cheap pre-flight: refuse before transferring anything when
            # the server is honest about the size.
            cl_header = resp.headers.get("content-length")
            if cl_header is not None:
                try:
                    cl = int(cl_header)
                except ValueError:
                    cl = -1
                if cl > max_bytes:
                    raise ProviderError(
                        f"image Content-Length {cl} exceeds the "
                        f"{max_bytes}-byte download cap"
                    )
            # Real enforcement: stop reading the moment the cap is passed,
            # so a chunked response with no Content-Length cannot allocate
            # without bound.
            body = _read_capped(resp, max_bytes=max_bytes, what="image")
            content_type = resp.headers.get("content-type", "image/jpeg").split(";")[0]
    return body, content_type


def extension_for_content_type(content_type: str) -> str:
    """Map an image content-type to a filename extension.

    Falls back to ``.img`` for unknown types; the orchestrator's
    ``verify_image`` step re-encodes and renames anyway, so the fallback
    only matters for direct provider use.
    """
    if "jpeg" in content_type or "jpg" in content_type:
        return ".jpg"
    if "png" in content_type:
        return ".png"
    if "webp" in content_type:
        return ".webp"
    return ".img"


def resolve_pointer(doc: Any, pointer: str) -> Any:
    """Resolve an RFC 6901 JSON Pointer against ``doc``.

    Spec: https://www.rfc-editor.org/rfc/rfc6901
    - Empty string "" refers to the whole document.
    - Tokens are separated by "/"; "~0" encodes "~" and "~1" encodes "/".
    - Array indices are numeric tokens.
    """
    if pointer == "":
        return doc
    if not pointer.startswith("/"):
        raise ProviderError(f"JSON pointer must start with '/': {pointer!r}")
    tokens = pointer[1:].split("/")
    current: Any = doc
    for token in tokens:
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict):
            if token not in current:
                raise ProviderError(f"JSON pointer token {token!r} not found in object")
            current = current[token]
        elif isinstance(current, list):
            if not token.isdigit():
                raise ProviderError(
                    f"JSON pointer token {token!r} is not a valid array index"
                )
            idx = int(token)
            if idx >= len(current):
                raise ProviderError(
                    f"JSON pointer array index {idx} out of range (len={len(current)})"
                )
            current = current[idx]
        else:
            raise ProviderError(f"JSON pointer cannot descend into scalar at {token!r}")
    return current
