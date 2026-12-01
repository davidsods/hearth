"""Web research sandbox: URL policy and fetch limits."""

from __future__ import annotations

import httpx
import pytest

from hearth_daemon.tools.web_research import (
    WebResearchError,
    fetch_page_text,
    html_to_text,
    validate_research_url,
)


def test_validate_blocks_non_http_schemes() -> None:
    with pytest.raises(WebResearchError):
        validate_research_url("file:///etc/passwd")


def test_validate_blocks_localhost() -> None:
    with pytest.raises(WebResearchError):
        validate_research_url("http://localhost/something")


def test_html_to_text_strips_script() -> None:
    raw = "<html><body><script>alert(1)</script><p>Hello</p></body></html>"
    assert "alert" not in html_to_text(raw)
    assert "Hello" in html_to_text(raw)


@pytest.mark.asyncio
async def test_fetch_page_text_uses_response() -> None:
    # Use httpx mock transport manually
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body><p>Hi web</p></body></html>")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        text = await fetch_page_text(
            "https://example.com/page",
            client=client,
        )
    assert "Hi web" in text


@pytest.mark.asyncio
async def test_fetch_rejects_oversized_body() -> None:
    huge = b"x" * 600_000

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=huge)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(WebResearchError, match="size limit"):
            await fetch_page_text(
                "https://example.org/big",
                max_bytes=1000,
                client=client,
            )