"""Opt-in SSRF guard for downloads of untrusted URLs.

Enabled per-config with ``allow_private_hosts=False`` (the default keeps
the historical behavior of fetching any http/https URL). When enabled,
the initial URL's host is resolved and rejected if it points at a
private, loopback, link-local, reserved or multicast address.

Limitations: redirects are followed by aiohttp and are not re-checked,
and DNS answers can change between check and connect (rebinding), so
this is defense-in-depth for bots that fetch user-supplied URLs, not a
complete SSRF boundary.
"""
from __future__ import annotations

import asyncio
import ipaddress
from urllib.parse import urlparse


async def ensure_url_allowed(url: str, allow_private_hosts: bool = True) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if allow_private_hosts:
        return
    host = parsed.hostname
    if not host:
        raise ValueError(f"URL has no host: {url!r}")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    except OSError as e:
        raise ValueError(f"Cannot resolve host {host!r}: {e}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            raise ValueError(
                f"Refusing to fetch non-public host {host!r} ({ip})")
