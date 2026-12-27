"""Keep web pages from sending the browser to private-network addresses (HEA-416)."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Literal

from hearth_nb.http_egress import egress_http_proxy_url

Reach = Literal["public", "private", "unknown"]


def resolve_host(host: str) -> list[str]:
    return [str(info[4][0]) for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]


def host_name_is_public(host: str) -> bool:
    """False for local names and private address literals. Does not resolve the name."""
    from hearth_nb.web_search_runtime import public_page_host_allowed

    return public_page_host_allowed(host)


async def host_reach(host: str) -> Reach:
    """Whether every address the host resolves to is public."""
    if not host_name_is_public(host):
        return "private"
    if egress_http_proxy_url() is not None:
        return "public"  # The proxy resolves, vets and pins the address itself.
    try:
        addresses = await asyncio.to_thread(resolve_host, host)
    except OSError:
        return "unknown"
    if not addresses:
        return "unknown"
    try:
        public = all(host_name_is_public(str(ipaddress.ip_address(address.partition("%")[0]))) for address in addresses)
    except ValueError:
        return "unknown"
    return "public" if public else "private"
