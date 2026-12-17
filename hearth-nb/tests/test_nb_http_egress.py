"""HTTP egress helper tests (HEA-242)."""

from __future__ import annotations

import socket

import httpx
import pytest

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
