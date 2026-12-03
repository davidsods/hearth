"""HTML parser unit tests against trimmed search fixtures."""

from __future__ import annotations

from pathlib import Path

from hearth_daemon.tools.web_search import (
    _ResultLinkParser,
    parse_bing_result_urls,
    parse_duckduckgo_lite_urls,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "web_search"


def test_parse_bing_fixture_python_site() -> None:
    html = (FIXTURES / "bing_python_site.html").read_text(encoding="utf-8")
    urls = parse_bing_result_urls(html, max_results=5)
    assert urls
    assert all("bing.com/ck/a" not in u for u in urls)
    assert any("python.org" in u or "merriam" in u for u in urls)


def test_parse_bing_fixture_sf_weather() -> None:
    html = (FIXTURES / "bing_sf_weather.html").read_text(encoding="utf-8")
    urls = parse_bing_result_urls(html, max_results=5)
    assert urls
    assert all("bing.com/ck/a" not in u for u in urls)
    assert any("accuweather.com" in u or "weather.com" in u for u in urls)


def test_parse_bing_fixture_pride_author() -> None:
    html = (FIXTURES / "bing_pride_author.html").read_text(encoding="utf-8")
    urls = parse_bing_result_urls(html, max_results=5)
    assert urls
    assert any("britannica" in u or "wikipedia" in u or "gutenberg" in u for u in urls)


def test_parse_ddg_lite_uddg_redirects() -> None:
    html = (FIXTURES / "ddg_lite_pride_author.html").read_text(encoding="utf-8")
    urls = parse_duckduckgo_lite_urls(html, max_results=5)
    assert "https://www.britannica.com/biography/Jane-Austen" in urls
    assert any("gutenberg.org" in u for u in urls)


def test_parse_ddg_html_result_links() -> None:
    html = (FIXTURES / "ddg_html_python_site.html").read_text(encoding="utf-8")
    parser = _ResultLinkParser()
    parser.feed(html)
    assert "https://www.python.org/" in parser.urls