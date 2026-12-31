"""HTTP egress helper tests (HEA-242)."""

from __future__ import annotations

import datetime as dt
import json
import socket
import ssl
import threading
from collections.abc import Iterator
from pathlib import Path

import certifi
import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from hearth_nb import web_search_runtime as runtime
from hearth_nb.web_search_runtime import fetch_https_page_sync_result


def test_wrap_style_no_proxy_allows_httpx_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bracketed [::1] in NO_PROXY breaks httpx env parsing (Claude review)."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:18443")
    with httpx.Client() as _client:
        pass


def _dns_answers(addresses: list[str], port: int | None) -> list[tuple]:
    return [
        (
            socket.AF_INET6 if ":" in address else socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            (address, port or 443, 0, 0) if ":" in address else (address, port or 443),
        )
        for address in addresses
    ]


@pytest.mark.parametrize("redirect", [False, True])
@pytest.mark.parametrize("blocked_answers", [
    [],
    ["10.0.0.1"],
    ["::1"],
    ["93.184.216.34", "::ffff:127.0.0.1"],
    ["169.254.169.254"],
    ["100.64.0.1"],
])
def test_direct_fetch_blocks_nonpublic_dns_before_contact(
    monkeypatch: pytest.MonkeyPatch, redirect: bool, blocked_answers: list[str],
) -> None:
    monkeypatch.delenv("HEARTH_NB_EGRESS_PROXY_PORT", raising=False)
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "0")
    first = "https://public.example/start"
    blocked = "https://blocked.example/destination"
    resolved: list[str] = []
    contacted: list[str] = []

    def resolve(host, port, *, type):
        resolved.append(host)
        addresses = ["93.184.216.34"] if host == "public.example" else blocked_answers
        return _dns_answers(addresses, port)

    def send(_transport, request):
        contacted.append(request.url.host)
        return httpx.Response(302, headers={"Location": blocked})

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    result = fetch_https_page_sync_result(first if redirect else blocked)
    assert not result.ok
    assert contacted == (["93.184.216.34"] if redirect else [])
    assert resolved == (["public.example", "blocked.example"] if redirect else ["blocked.example"])


@pytest.mark.parametrize("port", [None, 8443])
def test_direct_redirect_uses_pinned_ips_and_preserves_host_identity(
    monkeypatch: pytest.MonkeyPatch, port: int | None,
) -> None:
    monkeypatch.delenv("HEARTH_NB_EGRESS_PROXY_PORT", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://unused.example:8888")
    start = "https://example.com/start"
    authority = "cdn.example.com" if port is None else f"cdn.example.com:{port}"
    final = f"https://{authority}/article"
    events: list[tuple] = []
    addresses = {"example.com": "93.184.216.34", "cdn.example.com": "2606:4700::1111"}

    def resolve(host, port, *, type):
        return _dns_answers([addresses[host]], port)

    def send(_transport, request):
        events.append((
            request.url.host, request.url.port, request.headers["host"],
            request.extensions["sni_hostname"], request.headers.get("cookie"),
        ))
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/next", "Set-Cookie": "sid=value"})
        if request.url.path == "/next":
            return httpx.Response(302, headers={"Location": final})
        return httpx.Response(200, text="body")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    monkeypatch.setattr(runtime, "log_tool_redirect", lambda *args: events.append(args))

    result = fetch_https_page_sync_result(start)
    assert result.ok and result.text == "body" and result.final_url == final
    assert events == [
        ("93.184.216.34", None, "example.com", "example.com", None),
        ("research_web_page", "example.com", "example.com"),
        ("93.184.216.34", None, "example.com", "example.com", "sid=value"),
        ("research_web_page", "example.com", "cdn.example.com"),
        ("2606:4700::1111", port, authority, "cdn.example.com", None),
    ]


def test_proxy_hops_use_single_client_and_share_cookies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cookie set on redirect hop must reach the next hop (shared httpx.Client)."""
    monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_PORT", "18443")
    clients_created = 0

    class _CookieRedirectTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/start":
                return httpx.Response(
                    302,
                    request=request,
                    headers={
                        "location": "https://example.com/next",
                        "set-cookie": "sid=secret",
                    },
                )
            if request.headers.get("cookie") == "sid=secret":
                return httpx.Response(200, text="ok", request=request)
            return httpx.Response(403, request=request)

    _orig_client = httpx.Client

    def _counting_client(*args: object, **kwargs: object) -> httpx.Client:
        nonlocal clients_created
        clients_created += 1
        kwargs = dict(kwargs)
        kwargs.pop("proxy", None)
        kwargs["transport"] = _CookieRedirectTransport()
        return _orig_client(*args, **kwargs)

    monkeypatch.setattr("hearth_nb.web_search_runtime.httpx.Client", _counting_client)
    result = fetch_https_page_sync_result("https://example.com/start")
    assert result.ok is True
    assert result.text == "ok"
    assert clients_created == 1


@pytest.mark.parametrize(
    ("set_cookie", "next_url"),
    [
        ("sid=secret; Domain=example.com; Path=/", "https://cdn.example.com/article"),
        ("sid=secret; Path=/", "https://example.com:8443/article"),
        ("sid=secret; Path=/", "http://example.com/plain"),
    ],
)
def test_origin_change_redirect_clears_cookies(
    monkeypatch: pytest.MonkeyPatch,
    set_cookie: str,
    next_url: str,
) -> None:
    """Cookies must not cross subdomain, port-change, or https->http downgrade redirects."""
    monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_PORT", "18443")
    seen: list[tuple[str, str | None]] = []
    clients_created = 0

    class _CrossOriginCookieTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.headers.get("cookie")))
            if request.url.path == "/start":
                return httpx.Response(
                    302,
                    request=request,
                    headers={
                        "location": "https://example.com/same",
                        "set-cookie": set_cookie,
                    },
                )
            if request.url.path == "/same":
                return httpx.Response(
                    302,
                    request=request,
                    headers={"location": next_url},
                )
            return httpx.Response(200, text="ok", request=request)

    _orig_client = httpx.Client

    def _counting_client(*args: object, **kwargs: object) -> httpx.Client:
        nonlocal clients_created
        clients_created += 1
        kwargs = dict(kwargs)
        kwargs.pop("proxy", None)
        kwargs["transport"] = _CrossOriginCookieTransport()
        return _orig_client(*args, **kwargs)

    monkeypatch.setattr("hearth_nb.web_search_runtime.httpx.Client", _counting_client)
    result = fetch_https_page_sync_result("https://example.com/start")
    assert result.ok is True
    assert result.text == "ok"
    assert clients_created == 1
    assert seen == [
        ("https://example.com/start", None),
        ("https://example.com/same", "sid=secret"),
        (next_url, None),
    ]


def test_proxy_resolver_rejects_ipv4_mapped_cgnat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proxy address vetting must unwrap IPv4-mapped IPv6 and reject CGNAT/non-global IPs."""
    import ipaddress
    from hearth_nb.egress_proxy_resolve import ip_literal_forbidden, vetted_upstream_peer

    assert ip_literal_forbidden(ipaddress.ip_address("::ffff:100.64.0.1")) is True
    assert ip_literal_forbidden(ipaddress.ip_address("::ffff:169.254.169.254")) is True
    assert ip_literal_forbidden(ipaddress.ip_address("::ffff:93.184.216.34")) is False

    def _cgnat_getaddrinfo(host: str, port: int, type: int = 0) -> list[object]:
        del host, type
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:100.64.0.1", port, 0, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _cgnat_getaddrinfo)
    assert vetted_upstream_peer("cgnat.example.com", 443) is None


def test_cancelled_standalone_web_egress_aborts_redirect_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling run_with_web_egress must stop a standalone fetch before following more hops."""
    import asyncio
    import threading
    from hearth_nb.web_search_runtime import fetch_https_page_result, run_with_web_egress

    monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_PORT", "18443")
    first_hop_entered = threading.Event()
    release_first_hop = threading.Event()
    hops: list[str] = []

    class _SlowRedirectTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            hops.append(str(request.url))
            if request.url.path == "/start":
                first_hop_entered.set()
                release_first_hop.wait(timeout=5.0)
                return httpx.Response(
                    302,
                    request=request,
                    headers={"location": "https://example.com/after-cancel"},
                )
            return httpx.Response(200, text="should not reach", request=request)

    _orig_client = httpx.Client

    def _patched_client(*args: object, **kwargs: object) -> httpx.Client:
        kwargs = dict(kwargs)
        kwargs.pop("proxy", None)
        kwargs["transport"] = _SlowRedirectTransport()
        return _orig_client(*args, **kwargs)

    monkeypatch.setattr("hearth_nb.web_search_runtime.httpx.Client", _patched_client)

    async def _run() -> None:
        task = asyncio.create_task(
            run_with_web_egress(
                "research_web_page",
                ("example.com",),
                lambda: fetch_https_page_result("https://example.com/start"),
            )
        )
        while not first_hop_entered.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        release_first_hop.set()
        await asyncio.sleep(0.05)

    asyncio.run(_run())
    assert hops == ["https://example.com/start"]


def test_site_local_ipv6_is_forbidden() -> None:
    """Deprecated site-local IPv6 (fec0::/10) is reported global by Python; reject it."""
    import ipaddress
    from hearth_nb.egress_proxy_resolve import ip_literal_forbidden

    assert ip_literal_forbidden(ipaddress.ip_address("fec0::1")) is True
    assert ip_literal_forbidden(ipaddress.ip_address("2606:4700::1111")) is False


# --- HEA-359: live dual-origin pinned-IP TLS through the real connection pool ---

_ALPHA = "alpha.example"
_BETA = "beta.example"


def _write_test_pki(
    directory: Path, names: list[str],
) -> tuple[Path, dict[str, tuple[Path, Path]]]:
    """Ephemeral CA plus one leaf certificate per hostname (SAN = that hostname)."""
    now = dt.datetime.now(dt.timezone.utc)

    def _name(cn: str) -> x509.Name:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_subject = _name("HEA-359 test CA")
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_path = directory / "ca.pem"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))

    leaves: dict[str, tuple[Path, Path]] = {}
    for hostname in names:
        key = ec.generate_private_key(ec.SECP256R1())
        cert = (
            x509.CertificateBuilder()
            .subject_name(_name(hostname))
            .issuer_name(ca_subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False,
            )
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        cert_path = directory / f"{hostname}.pem"
        key_path = directory / f"{hostname}.key"
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        leaves[hostname] = (cert_path, key_path)
    return ca_path, leaves


class _LiveTlsOrigin:
    """Loopback HTTPS server on 127.0.0.1 selecting certificates by SNI.

    Responses advertise ``Connection: keep-alive`` and the socket stays open, so a
    client pool that kept idle connections would be free to reuse one across origins.
    """

    def __init__(
        self,
        leaves: dict[str, tuple[Path, Path]],
        routes: dict[tuple[str, str], tuple[int, dict[str, str], str]],
        *,
        force_cert: str | None = None,
    ) -> None:
        self.routes = routes
        self.connections = 0  # accepted TCP connections
        self.handshakes: list[str | None] = []  # SNI offered on each completed handshake
        self.requests: list[tuple[str | None, str, str]] = []  # (SNI, Host, path)
        self._lock = threading.Lock()
        self._contexts: dict[str, ssl.SSLContext] = {}
        for hostname, (cert, key) in leaves.items():
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert, key)
            self._contexts[hostname] = ctx
        self._force = force_cert is not None
        self._server_ctx = self._contexts[force_cert or next(iter(leaves))]
        self._server_ctx.sni_callback = self._on_sni
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        # A timeout lets the accept loop notice close() even where closing the listener
        # from another thread does not wake a blocked accept() (Linux).
        self._listener.settimeout(0.2)
        self.port = self._listener.getsockname()[1]
        self._closed = threading.Event()
        self._threads: list[threading.Thread] = []
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def _on_sni(self, ssl_socket, server_name, _context) -> None:
        ssl_socket._hea359_sni = server_name
        if not self._force and server_name in self._contexts:
            ssl_socket.context = self._contexts[server_name]

    def _accept_loop(self) -> None:
        while not self._closed.is_set():
            try:
                conn, _addr = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with self._lock:
                self.connections += 1
            thread = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            self._threads.append(thread)
            thread.start()

    def _serve(self, conn: socket.socket) -> None:
        conn.settimeout(10)
        try:
            tls = self._server_ctx.wrap_socket(conn, server_side=True)
        except OSError:
            conn.close()
            return
        sni = getattr(tls, "_hea359_sni", None)
        with self._lock:
            self.handshakes.append(sni)
        try:
            buffer = b""
            while True:
                while b"\r\n\r\n" not in buffer:
                    chunk = tls.recv(65536)
                    if not chunk:
                        return
                    buffer += chunk
                head, buffer = buffer.split(b"\r\n\r\n", 1)
                lines = head.decode("latin-1").split("\r\n")
                path = lines[0].split(" ")[1]
                host = ""
                for line in lines[1:]:
                    if line.lower().startswith("host:"):
                        host = line.split(":", 1)[1].strip()
                with self._lock:
                    self.requests.append((sni, host, path))
                hostname = host.rsplit(":", 1)[0]
                status, headers, body = self.routes.get((hostname, path), (404, {}, "missing"))
                payload = body.encode()
                reason = {200: "OK", 302: "Found", 404: "Not Found"}.get(status, "Status")
                out = [
                    f"HTTP/1.1 {status} {reason}",
                    f"Content-Length: {len(payload)}",
                    "Content-Type: text/plain; charset=utf-8",
                    "Connection: keep-alive",
                    *(f"{key}: {value}" for key, value in headers.items()),
                ]
                tls.sendall(("\r\n".join(out) + "\r\n\r\n").encode() + payload)
        except OSError:
            pass
        finally:
            try:
                tls.close()
            except OSError:
                pass

    def close(self) -> None:
        self._closed.set()
        self._listener.close()
        self._accept_thread.join(timeout=5)
        for thread in list(self._threads):
            thread.join(timeout=5)


@pytest.fixture
def live_tls_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator:
    """Trust an ephemeral CA; resolve the test hostnames to 127.0.0.1, treated as public."""
    monkeypatch.delenv("HEARTH_NB_EGRESS_PROXY_PORT", raising=False)
    ca_path, leaves = _write_test_pki(tmp_path, [_ALPHA, _BETA])
    # _PublicPageTransport uses trust_env=False, so point httpx's certifi bundle at the test CA.
    monkeypatch.setattr(certifi, "where", lambda: str(ca_path))

    real_getaddrinfo = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host in {_ALPHA, _BETA}:
            return _dns_answers(["127.0.0.1"], port)
        # The pinned connect itself resolves the IP literal through the real resolver.
        return real_getaddrinfo(host, port, *args, **kwargs)

    real_public = runtime._public_page_address

    def public_or_test_loopback(address) -> bool:
        # Only the SSRF address predicate is relaxed, and only for the loopback test server.
        return str(address) == "127.0.0.1" or real_public(address)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(runtime, "_public_page_address", public_or_test_loopback)
    servers: list[_LiveTlsOrigin] = []

    # Record the host each real TCP connect dials, delegating to the real backend unchanged.
    dialed: list[str] = []
    real_connect_tcp = runtime._DeadlineNetworkBackend.connect_tcp

    def recording_connect_tcp(self, host, port, *args, **kwargs):
        dialed.append(host)
        return real_connect_tcp(self, host, port, *args, **kwargs)

    monkeypatch.setattr(runtime._DeadlineNetworkBackend, "connect_tcp", recording_connect_tcp)

    def start(routes, *, force_cert: str | None = None) -> _LiveTlsOrigin:
        dialed.clear()
        server = _LiveTlsOrigin(leaves, routes, force_cert=force_cert)
        servers.append(server)
        server.dialed = dialed
        return server

    try:
        yield start
    finally:
        for server in servers:
            server.close()


def test_live_redirect_between_origins_on_same_pinned_ip_uses_fresh_tls_per_origin(
    live_tls_env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two HTTPS origins on one pinned IP: each hop gets its own handshake with its own SNI.

    Page reads close each redirect response without draining it, so a redirect hop never
    leaves an idle pooled connection behind. The finished (fully read) response does, so
    the fetch's own client sends one more request to the pinned IP just before it closes.
    With keepalive disabled that probe needs a new handshake; if keepalive were re-enabled
    it would ride the previous origin's TLS connection.
    """
    server = live_tls_env({})
    server.routes = {
        (_ALPHA, "/start"): (302, {"Location": f"https://{_BETA}:{server.port}/article"}, ""),
        (_BETA, "/article"): (200, {}, "beta body"),
        (_ALPHA, "/probe"): (200, {}, "probe"),
    }
    probes: list[int] = []
    real_exit = httpx.Client.__exit__

    def exit_after_probe(client, exc_type, *exc_info):
        try:
            if exc_type is None:
                probes.append(client.get(f"https://{_ALPHA}:{server.port}/probe").status_code)
        finally:
            real_exit(client, exc_type, *exc_info)

    monkeypatch.setattr(httpx.Client, "__exit__", exit_after_probe)
    result = fetch_https_page_sync_result(f"https://{_ALPHA}:{server.port}/start")
    monkeypatch.setattr(httpx.Client, "__exit__", real_exit)

    assert result.ok, result
    assert result.text == "beta body"
    assert result.final_url == f"https://{_BETA}:{server.port}/article"
    assert probes == [200]
    # Distinct TLS handshakes, one per origin, each offering that origin's hostname as SNI.
    assert server.handshakes == [_ALPHA, _BETA, _ALPHA]
    assert server.connections == 3
    # Every TCP connection dialed the vetted pinned IP literal, not the origin hostname.
    assert server.dialed == ["127.0.0.1"] * 3
    # Each request rode the connection whose handshake used its own hostname, with matching Host.
    assert server.requests == [
        (_ALPHA, f"{_ALPHA}:{server.port}", "/start"),
        (_BETA, f"{_BETA}:{server.port}", "/article"),
        (_ALPHA, f"{_ALPHA}:{server.port}", "/probe"),
    ]


def test_live_same_origin_redirect_on_pinned_ip_does_not_reuse_connection(live_tls_env) -> None:
    """A same-origin redirect is served over real pinned TLS with the origin's SNI and Host.

    Redirect responses are closed without being read, so httpcore discards their
    connections regardless of keepalive; the keepalive policy itself is checked by the
    probe in the dual-origin test above.
    """
    server = live_tls_env({})
    server.routes = {
        (_ALPHA, "/start"): (302, {"Location": "/next"}, ""),
        (_ALPHA, "/next"): (200, {}, "same origin"),
    }

    result = fetch_https_page_sync_result(f"https://{_ALPHA}:{server.port}/start")

    assert result.ok and result.text == "same origin"
    assert server.handshakes == [_ALPHA, _ALPHA]
    assert server.connections == 2
    assert server.dialed == ["127.0.0.1"] * 2


def test_live_pinned_https_rejects_certificate_for_other_hostname(
    live_tls_env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server on the pinned IP presenting another hostname's (CA-signed) cert fails verification."""
    good = live_tls_env({(_ALPHA, "/ok"): (200, {}, "alpha body")})
    ok = fetch_https_page_sync_result(f"https://{_ALPHA}:{good.port}/ok")
    assert ok.ok and ok.text == "alpha body"
    assert good.requests == [(_ALPHA, f"{_ALPHA}:{good.port}", "/ok")]
    assert good.dialed == ["127.0.0.1"]

    wrong = live_tls_env(
        {(_ALPHA, "/ok"): (200, {}, "alpha body"), (_BETA, "/ok"): (200, {}, "beta body")},
        force_cert=_BETA,
    )
    # The same endpoint and certificate succeed for the hostname the certificate names.
    named = fetch_https_page_sync_result(f"https://{_BETA}:{wrong.port}/ok")
    assert named.ok and named.text == "beta body"
    assert wrong.requests == [(_BETA, f"{_BETA}:{wrong.port}", "/ok")]

    errors: list[BaseException] = []
    real_hops = runtime._fetch_page_hops

    def recording_hops(url: str, *, max_bytes: int):
        try:
            return real_hops(url, max_bytes=max_bytes)
        except httpx.HTTPError as exc:
            errors.append(exc)
            raise

    monkeypatch.setattr(runtime, "_fetch_page_hops", recording_hops)
    bad = fetch_https_page_sync_result(f"https://{_ALPHA}:{wrong.port}/ok")
    assert not bad.ok
    assert bad.text == ""
    # The client rejected the certificate specifically for the hostname mismatch.
    assert len(errors) == 1 and isinstance(errors[0], httpx.ConnectError)
    causes = []
    cause: BaseException | None = errors[0]
    while cause is not None and cause not in causes:
        causes.append(cause)
        cause = cause.__cause__ or cause.__context__  # httpcore chains implicitly
    mismatches = [c for c in causes if isinstance(c, ssl.SSLCertVerificationError)]
    assert len(mismatches) == 1
    assert "Hostname mismatch" in str(mismatches[0])
    # The handshake reached the server, but no HTTP request was sent over the bad certificate.
    assert wrong.connections == 2
    assert wrong.dialed == ["127.0.0.1"] * 2
    assert wrong.requests == [(_BETA, f"{_BETA}:{wrong.port}", "/ok")]


def test_live_pinned_https_rejects_certificate_from_untrusted_ca(
    live_tls_env, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """A certificate for the right hostname signed by an unknown CA fails verification."""
    other_dir = tmp_path_factory.mktemp("other-ca")
    other_ca, other_leaves = _write_test_pki(other_dir, [_ALPHA])
    server = live_tls_env({(_ALPHA, "/ok"): (200, {}, "alpha body")})
    rogue = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    rogue.load_cert_chain(*other_leaves[_ALPHA])
    rogue.sni_callback = lambda tls, _name, _ctx: setattr(tls, "_hea359_sni", _name)
    server._server_ctx = rogue

    result = fetch_https_page_sync_result(f"https://{_ALPHA}:{server.port}/ok")
    assert not result.ok
    # The handshake reached the server, but no HTTP request was sent over the untrusted chain.
    assert server.connections == 1
    assert server.dialed == ["127.0.0.1"]
    assert server.requests == []

    # Trusting that other CA makes the same server succeed, so only the trust decision failed.
    monkeypatch.setattr(certifi, "where", lambda: str(other_ca))
    retried = fetch_https_page_sync_result(f"https://{_ALPHA}:{server.port}/ok")
    assert retried.ok and retried.text == "alpha body"
    assert server.requests == [(_ALPHA, f"{_ALPHA}:{server.port}", "/ok")]


@pytest.mark.parametrize("proxied", [False, True], ids=["direct", "proxy"])
def test_hea725_page_fetch_records_only_public_response_hops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proxied: bool,
) -> None:
    from hearth_nb.egress_policy import count_failures_in_window

    flag = "HEARTH_NB_OUTBOUND_REQUEST_LOG_ENABLED"
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    monkeypatch.delenv("HEARTH_NB_RESEARCH_FIXTURE", raising=False)
    monkeypatch.delenv(flag, raising=False)
    if proxied:
        monkeypatch.setenv("HEARTH_NB_EGRESS_PROXY_PORT", "18443")
    else:
        monkeypatch.delenv("HEARTH_NB_EGRESS_PROXY_PORT", raising=False)

    start = "https://private-user:private-password@Example.COM./private-start?token=private-token"
    final = "https://CDN.Example.COM:8443/private-article"
    seen: list[tuple[str, str, str | None]] = []

    def resolve(host, port, *, type):
        assert host in {"example.com.", "cdn.example.com"}
        return _dns_answers(["93.184.216.34"], port)

    def send(_transport, request):
        assert request.method == "GET" and request.read() == b""
        seen.append((
            request.url.path,
            request.headers.get("authorization", ""),
            request.headers.get("cookie"),
        ))
        if request.url.path == "/private-start":
            return httpx.Response(302, headers={
                "Location": "/private-next", "Set-Cookie": "sid=private-cookie",
            })
        if request.url.path == "/private-next":
            return httpx.Response(307, headers={"Location": final})
        if request.url.path == "/to-loopback":
            return httpx.Response(302, headers={"Location": "https://127.0.0.2/private-loopback"})
        assert request.url.path == "/private-article"
        return httpx.Response(200, text="private-response-body")

    def records() -> list[dict[str, object]]:
        if not log.exists():
            return []
        return [
            row
            for line in log.read_text(encoding="utf-8").splitlines()
            if (row := json.loads(line)).get("phase") == "request"
        ]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)

    assert fetch_https_page_sync_result(start).text == "private-response-body"
    assert records() == []

    monkeypatch.setenv(flag, "1")
    seen.clear()
    before = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    result = fetch_https_page_sync_result(start)
    assert result.ok and result.text == "private-response-body"
    assert result.final_url == "https://cdn.example.com:8443/private-article"
    assert [path for path, _, _ in seen] == ["/private-start", "/private-next", "/private-article"]
    assert seen[0][1].startswith("Basic ")
    assert seen[1][2] == "sid=private-cookie"

    denied = fetch_https_page_sync_result("https://example.com./to-loopback")
    assert not denied.ok and denied.status_code == 302
    after = dt.datetime.now(dt.timezone.utc)
    logged = records()
    assert [row["host"] for row in logged] == [
        "example.com", "example.com", "cdn.example.com", "example.com",
    ]
    for row in logged:
        timestamp = dt.datetime.fromisoformat(str(row["ts"]))
        assert before <= timestamp <= after
        assert row == {
            "kind": "tool",
            "phase": "request",
            "host": row["host"],
            "reason": "fetch_web_page",
            "request_body_bytes": 0,
            "ts": row["ts"],
        }
    assert count_failures_in_window(log, since_ts=before.timestamp(), until_ts=after.timestamp()) == 0

    seen.clear()
    assert not fetch_https_page_sync_result("https://[::1]/local").ok
    fixture = tmp_path / "pages.json"
    local_url = "https://fixture.example/report"
    fixture.write_text(json.dumps([{
        "anchors": "garden",
        "keywords": "report",
        "pages": {local_url: {"title": "Garden", "body": "Synthetic garden report."}},
    }]), encoding="utf-8")
    monkeypatch.setenv("HEARTH_NB_RESEARCH_FIXTURE", str(fixture))
    monkeypatch.setenv("HEARTH_NB_TEST_DAEMON", "1")
    assert fetch_https_page_sync_result(local_url).text == "Title: Garden\n\nSynthetic garden report."
    assert seen == []
    assert records() == logged
