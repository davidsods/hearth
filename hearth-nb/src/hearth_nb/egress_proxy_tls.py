"""TLS/HTTP client identity checks for CONNECT tunnels (HEA-242; stdlib only)."""

from __future__ import annotations

import struct

from hearth_nb.egress_hosts import normalize_egress_host

_TLS_HANDSHAKE = 0x16
_TLS_CLIENT_HELLO = 0x01
_SNI_EXTENSION_TYPE = 0


def parse_tls_client_hello_sni(data: bytes) -> str | None:
    """Return the first DNS SNI hostname from a TLS ClientHello, or None."""
    if len(data) < 5 or data[0] != _TLS_HANDSHAKE:
        return None
    record_len = int.from_bytes(data[3:5], "big")
    if len(data) < 5 + record_len:
        return None
    body = data[5 : 5 + record_len]
    if len(body) < 4 or body[0] != _TLS_CLIENT_HELLO:
        return None
    hello_len = int.from_bytes(body[1:4], "big")
    if len(body) < 4 + hello_len:
        return None
    pos = 4
    end = 4 + hello_len
    if pos + 2 > end:
        return None
    pos += 2  # client_version
    if pos + 32 > end:
        return None
    pos += 32  # random
    if pos + 1 > end:
        return None
    session_len = body[pos]
    pos += 1 + session_len
    if pos + 2 > end:
        return None
    cipher_len = int.from_bytes(body[pos : pos + 2], "big")
    pos += 2 + cipher_len
    if pos + 1 > end:
        return None
    comp_len = body[pos]
    pos += 1 + comp_len
    if pos + 2 > end:
        return None
    ext_total = int.from_bytes(body[pos : pos + 2], "big")
    pos += 2
    ext_end = min(end, pos + ext_total)
    while pos + 4 <= ext_end:
        ext_type = int.from_bytes(body[pos : pos + 2], "big")
        ext_len = int.from_bytes(body[pos + 2 : pos + 4], "big")
        pos += 4
        if pos + ext_len > ext_end:
            break
        ext_data = body[pos : pos + ext_len]
        pos += ext_len
        if ext_type != _SNI_EXTENSION_TYPE:
            continue
        sni = _parse_sni_extension(ext_data)
        if sni:
            return sni
    return None


def _parse_sni_extension(data: bytes) -> str | None:
    if len(data) < 2:
        return None
    list_len = int.from_bytes(data[0:2], "big")
    pos = 2
    end = min(len(data), 2 + list_len)
    while pos + 3 <= end:
        name_type = data[pos]
        name_len = int.from_bytes(data[pos + 1 : pos + 3], "big")
        pos += 3
        if pos + name_len > end:
            break
        name_bytes = data[pos : pos + name_len]
        pos += name_len
        if name_type == 0:
            try:
                host = name_bytes.decode("ascii")
            except UnicodeDecodeError:
                continue
            label = normalize_egress_host(host)
            if label:
                return label
    return None


def parse_http_host_header(data: bytes) -> str | None:
    try:
        text = data.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1", errors="replace")
    except (IndexError, UnicodeDecodeError):
        return None
    for line in text.split("\r\n")[1:]:
        if not line or line[0] in " \t":
            continue
        key, _, value = line.partition(":")
        if key.strip().lower() == "host":
            host_part = value.strip().split(":", 1)[0]
            label = normalize_egress_host(host_part)
            return label or None
    return None


def build_tls_client_hello(sni: str) -> bytes:
    """Minimal TLS 1.2 ClientHello with a single DNS SNI (for hermetic tests)."""
    host = sni.encode("ascii")
    sni_entry = b"\x00" + struct.pack("!H", len(host)) + host
    sni_list = struct.pack("!H", len(sni_entry)) + sni_entry
    sni_ext = struct.pack("!HH", _SNI_EXTENSION_TYPE, len(sni_list)) + sni_list
    extensions = struct.pack("!H", len(sni_ext)) + sni_ext
    session_id = b""
    cipher_suites = b"\x00\x2f"  # TLS_RSA_WITH_AES_128_CBC_SHA
    ciphers = struct.pack("!H", len(cipher_suites)) + cipher_suites
    comp_methods = b"\x01\x00"
    hello_body = (
        b"\x03\x03"
        + b"\x00" * 32
        + bytes([len(session_id)])
        + session_id
        + ciphers
        + comp_methods
        + extensions
    )
    handshake = b"\x01" + struct.pack("!I", len(hello_body))[1:] + hello_body
    return b"\x16\x03\x01" + struct.pack("!H", len(handshake)) + handshake


def verify_tunnel_client_identity(
    client_data: bytes,
    *,
    authorized_host: str,
    port: int,
) -> tuple[bool, str]:
    expected = normalize_egress_host(authorized_host)
    if not expected:
        return False, "invalid-authorized-host"
    if int(port) == 443:
        sni = parse_tls_client_hello_sni(client_data)
        if not sni:
            return False, "missing-tls-sni"
        if sni != expected:
            return False, f"sni-mismatch:{sni}"
        return True, "tls-sni-ok"
    if int(port) == 80:
        host = parse_http_host_header(client_data)
        if not host:
            return False, "missing-http-host"
        if host != expected:
            return False, f"host-mismatch:{host}"
        return True, "http-host-ok"
    return False, "identity-check-unsupported-port"