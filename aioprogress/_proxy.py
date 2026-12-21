"""Shared proxy handling for the downloader and the URL info fetcher.

HTTP proxies are passed per-request (``proxy=``/``proxy_auth=``/
``proxy_headers=`` request arguments), which works on every supported
aiohttp version; SOCKS proxies need a ProxyConnector from aiohttp-socks.
"""
from __future__ import annotations

import typing
from urllib.parse import unquote, urlparse

import aiohttp


def build_connector(validate_ssl: bool, proxy_url: typing.Optional[str] = None,
                    proxy_auth: typing.Optional[typing.Tuple[str, str]] = None):
    """Return a connector, using a SOCKS ProxyConnector when requested."""
    if proxy_url and proxy_url.startswith(('socks4://', 'socks5://', 'socks://')):
        try:
            import aiohttp_socks
            from aiohttp_socks import ProxyType
        except ImportError:
            raise ImportError(
                "aiohttp-socks is required for SOCKS proxy support. "
                "Install with: pip install aioprogress[socks]")

        parsed = urlparse(proxy_url)
        scheme = parsed.scheme.lower()
        proxy_type = ProxyType.SOCKS4 if scheme == 'socks4' else ProxyType.SOCKS5
        username = unquote(parsed.username) if parsed.username else None
        password = unquote(parsed.password) if parsed.password else None
        if proxy_auth:
            username, password = proxy_auth
        return aiohttp_socks.ProxyConnector(
            proxy_type=proxy_type,
            host=parsed.hostname or '127.0.0.1',
            port=parsed.port or 1080,
            username=username,
            password=password,
            rdns=scheme != 'socks4',
            ssl=validate_ssl,
        )
    if proxy_url and not proxy_url.startswith(('http://', 'https://')):
        raise ValueError(f"Unsupported proxy protocol: {proxy_url}")
    return aiohttp.TCPConnector(ssl=validate_ssl)


def proxy_request_kwargs(proxy_url: typing.Optional[str] = None,
                         proxy_auth: typing.Optional[typing.Tuple[str, str]] = None,
                         proxy_headers: typing.Optional[dict] = None) -> dict:
    """Per-request kwargs for HTTP proxies (empty for SOCKS/direct)."""
    if not proxy_url or not proxy_url.startswith(('http://', 'https://')):
        return {}
    kwargs: dict = {'proxy': proxy_url}
    if proxy_auth:
        kwargs['proxy_auth'] = aiohttp.BasicAuth(proxy_auth[0], proxy_auth[1])
    if proxy_headers:
        kwargs['proxy_headers'] = proxy_headers
    return kwargs
