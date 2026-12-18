"""DNS pinning and IP vetting for the egress CONNECT proxy (HEA-242; stdlib only)."""

from __future__ import annotations

import ipaddress
import socket

from hearth_nb.egress_hosts import normalize_egress_host

_METADATA_IPV4 = ipaddress.ip_address("169.254.169.254")
_CGNAT_V4 = ipaddress.ip_network("100.64.0.0/10")


def host_is_ip_literal(label: str) -> bool:
    text = normalize_egress_host(label)
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def ip_literal_forbidden(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if not addr.is_global:
        return True
    # Deprecated fec0::/10 site-local IPv6 is reported as global by Python.
    if isinstance(addr, ipaddress.IPv6Address) and addr.is_site_local:
        return True
    if addr.is_loopback or addr.is_private or addr.is_link_local or addr.is_multicast:
        return True
    if addr.is_reserved:
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr == _METADATA_IPV4:
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_V4:
        return True
    return False


def vetted_upstream_peer(hostname: str, port: int) -> tuple[str, int] | None:
    """Resolve once, refuse literals and forbidden addresses; returns ``(ip, port)``."""
    label = normalize_egress_host(hostname)
    if not label or host_is_ip_literal(label):
        return None
    try:
        infos = socket.getaddrinfo(label, port, type=socket.SOCK_STREAM)
    except OSError:
        return None
    for family, _type, _proto, _canon, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        try:
            addr = ipaddress.ip_address(str(sockaddr[0]))
        except ValueError:
            continue
        if ip_literal_forbidden(addr):
            continue
        return str(addr), port
    return None