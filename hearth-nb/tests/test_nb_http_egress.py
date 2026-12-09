"""HTTP egress helper tests (HEA-242)."""

from __future__ import annotations

import httpx
import pytest

from hearth_nb.web_search_runtime import _egress_proxy_fetch_enabled
from hearth_nb.web_search_runtime import fetch_https_page_sync_result


def test_wrap_style_no_proxy_allows_httpx_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bracketed [::1] in NO_PROXY breaks httpx env parsing (Claude review)."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:18443")
    with httpx.Client() as _client:
        pass


def test_proxy_fetch_disabled_without_proxy_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_EGRESS_PROXY_PORT", raising=False)
    assert _egress_proxy_fetch_enabled() is False


def test_fetch_legacy_path_uses_follow_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HEARTH_NB_EGRESS_PROXY_PORT", raising=False)
    calls: list[bool] = []

    def _mock_get(url: str, *, follow_redirects: bool = True, **kwargs: object) -> httpx.Response:
        calls.append(follow_redirects)
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            text="body",
        )

    monkeypatch.setattr(
        "hearth_nb.web_search_runtime.httpx.get",
        _mock_get,
    )
    result = fetch_https_page_sync_result("https://example.com/page")
    assert result.ok is True
    assert calls == [True]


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