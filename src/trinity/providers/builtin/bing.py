"""Bing Picture of the Day provider.

Fetches metadata from ``https://www.bing.com/HPImageArchive.aspx`` and
downloads the resulting JPEG. The metadata URL is the same one used by
many open-source Bing-POTD scripts and only requires a user-agent.

The provider expects these options:
- ``mkt``: market code (default ``"en-US"``).
- ``resolution``: requested resolution (default ``"1920x1080"``).
- ``index``: day offset (default ``0``).
- ``timeout``: per-request timeout in seconds (default 30).

Downloads stream through :mod:`trinity.providers.builtin._http`, which
enforces the HTTPS/SSRF rules and aborts once the 50 MiB cap is passed.
"""

from __future__ import annotations

from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from trinity.providers import FetchedImage, ProviderError

_METADATA_URL = "https://www.bing.com/HPImageArchive.aspx"
# Defaults used when fetch() is called directly (not via the schema-validated
# pipeline). The schema in BingOptions is the source of truth for validation;
# these are just the no-args defaults so direct tests work.
_DEFAULT_OPTIONS: dict[str, Any] = {
    "mkt": "en-US",
    "resolution": "1920x1080",
    "index": 0,
    "timeout": 30.0,
}


class BingOptions(BaseModel):
    """Validated options for the Bing provider."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    mkt: str = Field(
        default="en-US",
        description="Bing market code (e.g. en-US, en-GB, ja-JP).",
    )
    resolution: str = Field(
        default="1920x1080",
        description="Requested resolution (WxH).",
        pattern=r"^\d+x\d+$",
    )
    index: int = Field(
        default=0,
        description="Day offset (0 = today, 1 = yesterday, …).",
        ge=0,
    )
    timeout: float = Field(
        default=30.0,
        description="Per-request timeout in seconds.",
        gt=0,
        le=300,
    )


_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    )
}


def _image_metadata(opts: dict[str, Any]) -> dict[str, Any]:
    """Fetch the HPImageArchive metadata and return today's image entry.

    Shared by :func:`fetch` and :func:`probe` — the metadata document is
    ~1 KiB, so the probe path never touches the image itself.
    """
    params = {
        "format": "js",
        "idx": str(int(opts["index"])),
        "n": "1",
        "mkt": str(opts["mkt"]),
    }

    try:
        from trinity.providers.builtin import _http

        meta = _http.fetch_metadata_json(
            _METADATA_URL,
            params=params,
            headers=_HEADERS,
            timeout=float(opts["timeout"]),
        )
    except httpx.HTTPError as exc:
        # Covers timeouts, DNS/connection failures, and 4xx/5xx statuses.
        # Wrapped so the CLI reports a clean provider failure instead of
        # an "unexpected error" traceback for a transient network problem.
        raise ProviderError(f"bing provider: HTTP request failed: {exc}") from exc

    try:
        image_meta = meta["images"][0]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError(f"unexpected Bing metadata shape: {meta!r}") from exc
    if not isinstance(image_meta, dict):
        raise ProviderError(f"unexpected Bing metadata shape: {meta!r}")
    return image_meta


def fetch(options: dict[str, Any]) -> FetchedImage:
    """Fetch today's Bing Picture of the Day as JPEG bytes.

    Options are pre-validated by :class:`BingOptions` at config load
    time; this function receives the validated dict.  Raises
    :class:`ProviderError` for runtime failures: network errors,
    non-2xx responses, unexpected metadata shapes, and downloads
    exceeding the size cap.
    """
    opts = {**_DEFAULT_OPTIONS, **options}

    image_meta = _image_metadata(opts)
    rel_url = image_meta.get("url")

    if not isinstance(rel_url, str) or not rel_url.startswith("/"):
        raise ProviderError(f"Bing returned non-relative image URL: {rel_url!r}")
    image_url = "https://www.bing.com" + rel_url

    # Force the requested resolution if the URL has the placeholder.
    if "{resolution}" in image_url:
        image_url = image_url.replace("{resolution}", str(opts["resolution"]))

    from trinity.providers.builtin import _http

    data, content_type = _http.download_image(
        image_url, headers=_HEADERS, timeout=float(opts["timeout"])
    )
    return FetchedImage(
        data=data,
        content_type=content_type,
        suggested_extension=".jpg",
    )


def probe(options: dict[str, Any]) -> str:
    """Cheap change probe: fetch only the metadata document.

    The token prefers ``hsh`` (the content hash Bing publishes per
    image), falling back to ``urlbase``/``url``.  The market is folded
    in because the same day maps to different images per market.
    """
    opts = {**_DEFAULT_OPTIONS, **options}
    image_meta = _image_metadata(opts)
    identity = (
        image_meta.get("hsh") or image_meta.get("urlbase") or image_meta.get("url")
    )
    if not isinstance(identity, str) or not identity:
        raise ProviderError(
            f"Bing metadata has no usable image identity: {image_meta!r}"
        )
    return f"{opts['mkt']}:{identity}"
