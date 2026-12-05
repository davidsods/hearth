"""search_web / research_web_page network helpers (HEA-161; MIT ddgs via existing lock)."""

from __future__ import annotations

import httpx

from hearth_nb.egress_policy import to_thread_with_context


def search_web_sync(query: str, *, max_results: int = 5) -> str:
    """Sync ddgs text search (primp client inside ddgs; runs on worker thread)."""
    from ddgs import DDGS

    q = (query or "").strip()
    if not q:
        return "TOOL_ERROR: empty search query"
    rows = DDGS(timeout=5).text(q, max_results=max_results, backend="auto") or []
    lines: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        href = str(row.get("href") or "").strip()
        if href:
            lines.append(href)
    if not lines:
        return "Search returned no URLs."
    return "Search results:\n" + "\n".join(lines[:max_results])


async def search_web(query: str, *, max_results: int = 5) -> str:
    return await to_thread_with_context(search_web_sync, query, max_results=max_results)


def fetch_https_page_sync(url: str, *, max_bytes: int = 32_000) -> str:
    response = httpx.get(url, follow_redirects=True, timeout=8.0)
    response.raise_for_status()
    text = response.text
    if len(text) > max_bytes:
        text = text[:max_bytes]
    return text or "(empty page)"


async def fetch_https_page(url: str) -> str:
    return await to_thread_with_context(fetch_https_page_sync, url)