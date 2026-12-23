"""HEA-144: search_web falls back to one DuckDuckGo HTML GET when every ddgs backend is empty."""

from __future__ import annotations

import httpx

from hearth_nb import web_search_runtime as runtime

_PAGE = """
<div class="result"><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2F2025_Tour_de_France&amp;rut=abc">Tour</a></div>
<div class="result"><a class="result__a" href="https://example.org/direct">Direct</a></div>
<div class="result"><a class="result__a" href="//duckduckgo.com/y.js?ad_provider=x">Ad</a></div>
<div class="result"><a class="result__a" href="javascript:alert(1)">Bad</a></div>
<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2F2025_Tour_de_France">Dup</a></div>
"""


def test_parser_unwraps_redirects_and_drops_ads_and_bad_schemes() -> None:
    assert runtime._ddg_html_result_urls(_PAGE, 5) == [
        "https://en.wikipedia.org/wiki/2025_Tour_de_France",
        "https://example.org/direct",
    ]


def test_parser_respects_max_results_and_empty_input() -> None:
    assert runtime._ddg_html_result_urls(_PAGE, 1) == [
        "https://en.wikipedia.org/wiki/2025_Tour_de_France"
    ]
    assert runtime._ddg_html_result_urls("", 5) == []


def _patch_client(monkeypatch, handler) -> None:
    real = httpx.Client

    def make(**kwargs):
        kwargs.pop("proxy", None)
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(runtime.httpx, "Client", make)


def test_fallback_returns_urls_on_200(monkeypatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text=_PAGE)

    _patch_client(monkeypatch, handler)
    urls = runtime._ddg_html_fallback("tour de france", max_results=3, proxy=None)
    assert urls[0] == "https://en.wikipedia.org/wiki/2025_Tour_de_France"
    assert seen[0].url.host == "html.duckduckgo.com"
    assert seen[0].url.params["q"] == "tour de france"


def test_fallback_empty_on_challenge_or_error(monkeypatch) -> None:
    _patch_client(monkeypatch, lambda request: httpx.Response(202, text=_PAGE))
    assert runtime._ddg_html_fallback("q", max_results=3, proxy=None) == []

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    _patch_client(monkeypatch, boom)
    assert runtime._ddg_html_fallback("q", max_results=3, proxy=None) == []


def test_free_search_uses_fallback_only_when_rotation_is_empty(monkeypatch) -> None:
    monkeypatch.setattr("hearth_nb.http_egress.egress_http_proxy_url", lambda: "http://127.0.0.1:1")
    monkeypatch.setattr(runtime, "_ddg_html_fallback", lambda q, **kw: ["https://fallback.example/x"])
    monkeypatch.setattr(runtime, "_ddgs_rotation", lambda q, **kw: [])
    assert runtime._free_engine_search_sync("q", max_results=3) == ["https://fallback.example/x"]
    monkeypatch.setattr(runtime, "_ddgs_rotation", lambda q, **kw: ["https://ddgs.example/y"])
    assert runtime._free_engine_search_sync("q", max_results=3) == ["https://ddgs.example/y"]
