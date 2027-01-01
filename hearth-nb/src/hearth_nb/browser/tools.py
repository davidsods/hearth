"""Read-only browser tools (HEA-227 slice 1)."""

from __future__ import annotations

import os
import re
from dataclasses import replace
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, unquote_plus, urlsplit

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.browser.long_page import relevant_page_text
from hearth_nb.browser.backend import (
    _MAX_PAGE_LINKS,
    PROFILE_BUSY,
    PROFILE_DEBUG_DISABLED,
    PROFILE_UNAVAILABLE,
    BrowserPageState,
    PlaywrightBrowserBackend,
    ensure_browser_page,
    get_browser_backend,
    visible_text_from_html,
)
from hearth_nb.browser.content import (
    MAX_BROWSER_VISIBLE_TEXT_CHARS,
    browser_display_url,
    _UNTRUSTED_START,
    browser_source_text,
    cap_browser_visible_text,
    safe_browser_url,
    sanitize_browser_text,
    wrap_browser_page_for_tool,
)
from hearth_nb.browser.evidence import (
    BrowserToolName,
    PageObservation,
    PageOutcome,
    tool_result_reference_overhead,
    visible_char_count,
)
from hearth_nb.browser.flags import browser_disabled_message, nb_browser_enabled
from hearth_nb.browser.handoff import PAYMENT, PageControls, navigation_barrier, reading_barrier
from hearth_nb.browser.page_scripts import missing_content_note
from hearth_nb.browser.runtime import (
    browser_host_scope,
    signed_in_profile_turn_refusal,
    browser_session,
    set_browser_session,
)
from hearth_nb.browser.scope import PAGE_UNAVAILABLE, BrowserHostScope, navigation_url
from hearth_nb.browser.takeover import takeover_turn_active
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.egress_policy import user_egress_tool
from hearth_nb.flags import flag_env_value, nb_browser_actions_enabled, nb_browser_form_controls_enabled
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.watch.privacy import url_has_credentials
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message

_BROWSER_TOOL_NAMES = frozenset({
    "browser_open",
    "browser_read",
    "browser_extract",
    "browser_find_links",
})

# AgentRunner offloads results above 4,000 chars, showing only a preview to the model.
_MODEL_RESULT_LIMIT = 4_000
_LONG_PAGE_LINK_CHARS = 800  # Kept free for links when a long page is cut to fit.

_CART_LABELS = ("Cart item", "Unit price", "Total")
_CART_PRICE = re.compile(r"[$€£](?:[0-9]{1,7}|[0-9]{1,3}(?:,[0-9]{3}){1,2})\.[0-9]{2}")


async def _checkout_summary(
    browser: PlaywrightBrowserBackend, state: BrowserPageState, scope: BrowserHostScope,
) -> str:
    """Read explicit single-item cart lines from Chromium, with no HTML or control-value fallback."""
    origin = scope._reply_url(state.url, origin_only=True)
    if not origin.startswith(("https://", "http://")):
        return ""
    if (browser.signed_in_profile or browser.manual_control
            or browser.current_page() is not state or browser._page is None):
        return ""
    page = browser._page
    try:
        # The unsigned browser can run site scripts. Use the same isolated
        # browser world as table capture so DOM APIs cannot be replaced by the site.
        cdp = await page.context.new_cdp_session(page)
        try:
            frames = await cdp.send("Page.getFrameTree")
            world = await cdp.send("Page.createIsolatedWorld", {
                "frameId": frames["frameTree"]["frame"]["id"],
            })
            result = await cdp.send("Runtime.evaluate", {
                "contextId": world["executionContextId"],
                "returnByValue": True,
                "expression": r"""(() => {
                    const range = document.createRange();
                    let text = '';
                    function collect(node) {
                        if (text.length > LIMIT) return;
                        if (node.nodeType === Node.TEXT_NODE) {
                            range.selectNodeContents(node);
                            if (Array.from(range.getClientRects()).some(rect => rect.width && rect.height))
                                text += node.data.slice(0, LIMIT + 1 - text.length);
                        } else if (node.nodeType === Node.ELEMENT_NODE) {
                            if (node.matches('[hidden], [aria-hidden="true"], script, style, select, textarea, button'))
                                return;
                            const style = getComputedStyle(node);
                            if (style.display === 'none' || style.visibility !== 'visible' ||
                                style.opacity === '0' || style.contentVisibility === 'hidden' ||
                                style.clip !== 'auto' || style.clipPath !== 'none') return;
                            const block = !style.display.startsWith('inline') || node.localName === 'br';
                            if (block) text += '\n';
                            for (const child of node.childNodes) collect(child);
                            if (block) text += '\n';
                        }
                    }
                    if (!document.body || getComputedStyle(document.documentElement).display === 'none' ||
                        getComputedStyle(document.documentElement).opacity === '0') return null;
                    collect(document.body);
                    return text.length <= LIMIT ? {url: location.href, text} : null;
                })()""".replace("LIMIT", str(MAX_BROWSER_VISIBLE_TEXT_CHARS)),
            })
            snapshot = result.get("result", {}).get("value")
        finally:
            await cdp.detach()
    except Exception:  # Browser errors can contain private page data.
        return ""
    if (not snapshot or snapshot["url"] != state.url or browser.current_page() is not state
            or browser._page is not page or browser.manual_control):
        return ""

    values = {label.casefold(): [] for label in _CART_LABELS}
    for line in snapshot["text"].splitlines():
        label, separator, value = line.partition(":")
        if separator and (key := " ".join(label.split()).casefold()) in values:
            values[key].append(" ".join(value.split()))
    if any(len(matches) != 1 for matches in values.values()):
        return ""
    item, unit, total = (matches[0] for matches in values.values())
    if not re.fullmatch(r"[^\W_][\w '\u2019-]{0,99}", item) or not (
        _CART_PRICE.fullmatch(unit) and _CART_PRICE.fullmatch(total)
    ):
        return ""
    summary = f"Cart item: {item}\nUnit price: {unit}\nTotal: {total}"
    return summary if summary == sanitize_browser_text(redact_secrets(scope.mask_reply(summary))) else ""


def _model_result_limit(scope: BrowserHostScope) -> int:
    """The runner's tool-result cap; never above the 4,000 chars Hearth configures."""
    limit = scope.tool_result_char_limit
    if not isinstance(limit, int) or limit <= 0:
        return _MODEL_RESULT_LIMIT
    return min(limit, _MODEL_RESULT_LIMIT)


def _preview_page_text_chars(
    body: str, visible: str, *, url: str, opened_prefix: str, bucket: Path | None
) -> int:
    if not visible:
        return 0
    scope = browser_host_scope()
    if bucket is None:
        if scope is None or not scope.tool_results_truncated_inline:
            # Unknown whether or where the result was offloaded: fail closed.
            return 0
    header = f"{opened_prefix}Content from {browser_display_url(url).strip()}:\n\n{_UNTRUSTED_START}:"
    if not body.startswith(header):
        return 0
    text_start = body.find("\n", len(header)) + 1
    visible = browser_source_text(cap_browser_visible_text(visible))
    if not text_start or not body.startswith(visible, text_start):
        return 0

    # The call ID is unknown here. Bound the resolved path by the actual bucket
    # and the filesystem's maximum filename length, including the .txt suffix.
    if bucket is None:
        # No workspace: nanobot returns body[:4000] plus a truncation suffix, with no tail.
        limit = _MODEL_RESULT_LIMIT if scope is None else _model_result_limit(scope)
        return visible_char_count(body[text_start:min(limit, text_start + len(visible))])
    try:
        bucket = bucket.resolve()
        existing_dir = next(path for path in (bucket, *bucket.parents) if path.is_dir())
        if existing_dir == bucket and any(path.is_symlink() for path in bucket.iterdir()):
            return 0
        name_max = os.pathconf(existing_dir, "PC_NAME_MAX")
    except (OSError, RuntimeError, StopIteration, ValueError):
        return 0
    if name_max <= 0:
        return 0
    reference_overhead = tool_result_reference_overhead(len(body))
    path_chars = len(str(bucket)) + 1 + name_max
    limit = _MODEL_RESULT_LIMIT if scope is None else _model_result_limit(scope)
    available = limit - reference_overhead - path_chars
    if available <= 0:
        # The reference may collapse to a path with no preview.
        return 0

    # Match the pinned nanobot preview split and reserve the separator even
    # when the lower bound for the tail is zero.
    separator_chars = len("\n...\n")
    tail_chars = min(1200, max(0, (available - separator_chars) // 4))
    head_chars = max(0, available - separator_chars - tail_chars)
    text_end = text_start + len(visible)
    head = body[text_start:min(head_chars, text_end)]
    # HEA-332: if saving the offloaded result fails, nanobot falls back to body[:limit]
    # with no tail preview. Count only the head preview, which that fallback also keeps,
    # so the evidence never exceeds the page text the model actually saw.
    return visible_char_count(head)


def _fit_long_page(state: BrowserPageState, scope: BrowserHostScope, *, extra: int, list_links: bool) -> str:
    """HEA-421: the parts of a long page that match the request, sized so the model sees all of it."""
    text = sanitize_browser_text(scope.mask_filled(state.full_text or state.text))
    links = sum(len(browser_display_url(href)) + len(label) + 5 for href, label in state.links or ()) if list_links else 0
    room = _model_result_limit(scope) - len(wrap_browser_page_for_tool(state.url, "-")) - extra - 60
    return relevant_page_text(text, scope.request, max_chars=max(400, room - min(links, _LONG_PAGE_LINK_CHARS)))


def _list_page_links(
    state: BrowserPageState, scope: BrowserHostScope, *, text: str = "", opened: str = "", closing: str = ""
) -> tuple[str | None, int]:
    if not state.links:
        return None, 0
    prefix = f"{text}\n\nLinks:\n" if text else ""
    # HEA-402: budget against the effective runner cap so every listed row reaches the model.
    limit = _model_result_limit(scope) - len(opened) - len(closing)
    remaining = limit - len(wrap_browser_page_for_tool(state.url, "-")) + 1
    remaining -= len(prefix)
    max_notice = f"({len(state.links)} more links omitted)"
    candidates: list[tuple[str, str, int]] = []
    for href, label in state.links:
        # HEA-346: scrub labels like page text; a trailing "?" or "#" would eat the ": " separator.
        safe_label = " ".join(sanitize_browser_text(label).split()).rstrip("?#").strip() or "(link)"
        line = f"- {safe_label}: {href}"
        if sanitize_document_text(line) == line:
            candidates.append((href, f"- {safe_label}: {browser_display_url(href)}", len(line) + 1))

    def pack(budget: int) -> list[tuple[str, str]]:
        listing: list[tuple[str, str]] = []
        for href, line, size in candidates:
            if size <= budget:
                budget -= size
                listing.append((href, line))
        return listing

    # Reserve space for the omission notice only when at least one link will be omitted.
    listing = pack(remaining + 1)
    if len(listing) != len(state.links):
        listing = pack(remaining - len(max_notice) - 1)
    if not listing:
        if text:
            # Keep the ordinary page read; add the notice only if it fits within the cap.
            page = wrap_browser_page_for_tool(state.url, text)
            with_notice = f"{page}\n\n{max_notice}"
            # A page read already over the cap is offloaded either way; keep its notice.
            return (page if len(page) <= limit < len(with_notice) else with_notice), 0
        return max_notice, 0
    lines = [line for _, line in listing]
    if omitted := len(state.links) - len(listing):
        lines.append(f"({omitted} more links omitted)")
    body = wrap_browser_page_for_tool(state.url, prefix + "\n".join(lines))
    shown = [href for href, _ in listing]
    if shown:
        # HEA-346: a link counts as shown only if its exact href survived the page scrubber in a row.
        rows = [row for row in body.splitlines() if row.startswith("- ")]
        scope.note_link_listing(state.url, (
            href for href in shown
            if href == browser_display_url(href) and any(row.endswith(f": {href}") for row in rows)), opened + body + closing)
    return body, len(shown)


async def _execute_page_tool(
    tool: BrowserToolName, *, url: str | None = None, query: str = "", selector: str = ""
) -> ToolResult:
    scope = browser_host_scope()
    observation = PageObservation(tool, url or "", None, "failed")
    try:
        if not nb_browser_enabled():
            return ToolResult(browser_disabled_message())
        if scheduled_run_active():
            return ToolResult.error("TOOL_ERROR: Browser tools require an interactive turn.")
        if refusal := signed_in_profile_turn_refusal():
            return ToolResult.error(refusal)
        if scope is None:
            return ToolResult("TOOL_ERROR: browser turn was not initialized")
        if scope.handoff:
            return ToolResult.error(scope.handoff)
        session = browser_session()
        if session is None:
            session = await get_browser_backend()
            set_browser_session(session)
        scope.signed_in_profile = isinstance(session, PlaywrightBrowserBackend) and session.signed_in_profile
        previous = scope.last_page
        recovering = (scope.actions_enabled and bool(previous) and session.page is None
                      and (tool == "browser_read" or tool == "browser_open" and scope.takeover_recovery))
        if recovering:
            # Recover the exact approved URL without showing its private query to the model.
            if scope.takeover_recovery:
                scope._takeover_query = urlsplit(previous).query  # Keep masking after redirects.
            scope.takeover_recovery = False
            url = previous
        if scope.actions_enabled and url and scope.may_open_url(url)[0]:
            labels = " ".join(label for href, label in (session.page.links or ()) if href == url) if session.page else ""
            if step := navigation_barrier(
                url, labels, signed_in_profile=scope.signed_in_profile or scope.is_site_link(url) or scope.is_named_link(url),
                reading=scope.reading,
            ):
                return ToolResult.error(scope.stop(url, step))
        with user_egress_tool(tool, declared_hosts=tuple(sorted(scope.allowed_hosts()))):
            state, acquired = await ensure_browser_page(session, tool=tool, scope=scope, url=url)
        observation = acquired
        if not isinstance(state, str):
            observation = replace(observation, page_title=state.title)
        if scope.handoff:
            return ToolResult.error(scope.handoff)
        if isinstance(state, str):
            if state in (PROFILE_BUSY, PROFILE_DEBUG_DISABLED, PROFILE_UNAVAILABLE):
                return ToolResult.error(state)
            if recovering:
                scope.unavailable_pages.add(navigation_url(previous))
                return ToolResult.error("TOOL_ERROR: Could not restore the last browser page.")
            if scope.actions_enabled and url and acquired.outcome == "failed":
                display_url = safe_browser_url(url)
                scope.unresolved_open_failures[navigation_url(url)] = display_url
                scope.open_failure_reasons[navigation_url(url)] = acquired.failure
                reason = f" {acquired.failure}" if acquired.failure else ""
                recovery = " Use browser_read to recover the last page and see its current links." if previous else ""
                return ToolResult.error(f"TOOL_ERROR: I could not open {display_url}.{reason}{recovery}")
            if scope.actions_enabled and url is None and previous and session.page is None:
                scope.unavailable_pages.add(navigation_url(previous))
                return ToolResult.error(f"TOOL_ERROR: {PAGE_UNAVAILABLE} Use browser_read to recover the last page.")
            if tool == "browser_open" and state.strip().lower().startswith("tool_error"):
                if acquired.failure:
                    return ToolResult(
                        f"TOOL_ERROR: Could not fetch {safe_browser_url(url or '')}. {acquired.failure} "
                        "Tell the user why. Do not invent content."
                    )
                return ToolResult(page_fetch_failed_tool_message(browser_display_url(url or "")))
            return ToolResult(state)
        wall_note = ""
        if scope.actions_enabled:
            step, wall_note = reading_barrier(state.url, state.html, state.text, reading=scope.reading)
            if step:
                if (step == PAYMENT and flag_env_value("HEARTH_NB_BROWSER_CHECKOUT_HANDOFF_ENABLED")
                        and isinstance(session, PlaywrightBrowserBackend)):
                    summary = await _checkout_summary(session, state, scope)
                    if summary and not scope.handoff:
                        scope.handoff = f"{scope.stop(state.url, step, origin_only=True)}\n\n{summary}"
                return ToolResult.error(scope.stop(state.url, step))
        queries: set[str] = set()
        if takeover_turn_active():
            queries = {urlsplit(candidate).query for candidate in (url or "", state.url)}
            queries.add(getattr(scope, "_takeover_query", ""))
        echoes = queries | {pair.partition("=")[2] for query in queries for pair in query.replace(";", "&").split("&")
                            if url_has_credentials(SplitResult("", "", "", pair.partition("=")[0], "")) or
                            unquote_plus(pair.partition("=")[0]).casefold() in {"state", "code_verifier"}}
        echoes |= {form for value in echoes for form in (unquote_plus(value), escape(value), escape(unquote_plus(value)))}
        pattern = re.compile("|".join(map(re.escape, sorted(echoes - {""}, key=len, reverse=True))) or r"(?!)")
        if queries - {""} and state.links:
            state = replace(state, links=tuple((href, pattern.sub("••••", label)) for href, label in state.links))
        note = ""
        if scope.actions_enabled and isinstance(session, PlaywrightBrowserBackend):
            note = missing_content_note(
                state.html, state.text, scripts_ran=session.scripts_ran, title=state.title,
            )
        click_note = ""
        if scope.named_clicks and tool != "browser_extract" and state.links is not None:
            named = await session.named_controls() if isinstance(session, PlaywrightBrowserBackend) else []
            if named is not None:
                click_note = scope.note_click_options(state.url, state.links, named)
        if scope.click_by_name and state.links:
            # The link the user named must not be the one a long list leaves out.
            wanted = {option.target for option in scope.click_matches() or ()}
            state = replace(state, links=tuple(sorted(state.links, key=lambda link: link[0] not in wanted))[:_MAX_PAGE_LINKS])
        if tool == "browser_find_links":
            if state.links is None:
                return ToolResult("Links unavailable on this page")
            closing = f"\n\n{click_note}" if click_note else ""
            body, link_count = _list_page_links(state, scope, closing=closing)
            observation = replace(observation, link_count=link_count)
            # HEA-607: a page that didn't fill in can't show that it has no links.
            return ToolResult((body or note or "No links found on the page.") + closing)

        raw_text = scope.mask_filled(state.text)
        source_text = browser_source_text(raw_text)
        if tool == "browser_extract":
            html, fragment = state.html, ""
            if scope.actions_enabled and (query or "").strip() and state.full_text:
                raw_text = scope.mask_filled(state.full_text)  # HEA-421: search past the capture limit.
            if (selector or "").strip() and isinstance(session, PlaywrightBrowserBackend) and session.signed_in_profile:
                html = ""  # A missing or hidden DOM match must never fall back to raw markup.
                fragment = await session.capture_visible_text(selector.strip())
            raw_text, source_text = (
                (fragment, browser_source_text(fragment)) if fragment
                else _extract_fragment(html, raw_text, query=query, selector=selector)
            )
            raw_text, source_text = scope.mask_filled(raw_text), scope.mask_filled(source_text)
            if not raw_text:
                # The current turn may have no other observation of a carried-over page.
                outcome = acquired.outcome if acquired.outcome in {"filtered", "no_text"} else "failed"
                observation = replace(observation, outcome=outcome)
                return ToolResult("TOOL_ERROR: browser_extract found no matching text.")

        raw_text, source_text = (pattern.sub("••••", text) for text in (raw_text, source_text))
        body, link_count = None, 0
        opened_prefix = ""
        closing = "".join(f"\n\n{line}" for line in (note, wall_note, click_note) if line)
        if tool == "browser_open":
            safe_url = sanitize_document_text(browser_display_url(state.url)) or "[page]"
            opened_prefix = f"Opened {safe_url}\n\n"
        if scope.actions_enabled and tool != "browser_extract":
            controls_room = 700 if tool == "browser_read" and "<form" in state.html.lower() else 0
            # HEA-641: keep room for links only when this result lists them.
            list_links = tool == "browser_read" or scope.stay_on_page or scope.site_links or bool(scope.named_clicks)
            if fitted := _fit_long_page(
                state, scope, extra=len(opened_prefix) + controls_room + len(closing), list_links=list_links,
            ):
                raw_text = source_text = pattern.sub("••••", fitted)
        if tool == "browser_read":
            if scope.signed_in_profile and isinstance(session, PlaywrightBrowserBackend):
                controls = await session.capture_visible_controls()  # Rendered controls only.
            else:
                controls = PageControls(state.html).targets if scope.actions_enabled else []
                if controls and hasattr(session, "live_control_states"):
                    controls = _with_live_control_states(controls, await session.live_control_states())
            if nb_browser_form_controls_enabled() and isinstance(session, PlaywrightBrowserBackend):
                form_controls = await session.capture_form_controls()
                # Redact first: a masked character inside a secret would stop it being recognized.
                controls = [scope.mask_filled(redact_secrets(line)) for line in form_controls + controls]
            if targets := controls:
                raw_text = sanitize_document_text(raw_text) + "\n\nControls:\n" + pattern.sub("••••", "\n".join(targets[:8]))
            body, link_count = _list_page_links(state, scope, text=raw_text if targets else sanitize_document_text(raw_text), closing=closing)
        if tool == "browser_open":
            if scope.actions_enabled and list_links:
                # HEA-594, HEA-421: give the real links now. Without them the model makes up addresses.
                body, link_count = _list_page_links(
                    state, scope, text=sanitize_document_text(raw_text), opened=opened_prefix, closing=closing,
                )
        body = opened_prefix + (body or wrap_browser_page_for_tool(state.url, raw_text)) + closing

        visible = sanitize_browser_text(source_text)
        shown_chars = visible_char_count(visible)
        outcome: PageOutcome = "text" if shown_chars else ("filtered" if raw_text else "no_text")
        limit = _model_result_limit(scope)
        text_chars = min(shown_chars, limit)
        if len(body) > limit:
            text_chars = _preview_page_text_chars(
                body, visible, url=state.url, opened_prefix=opened_prefix, bucket=scope.tool_result_bucket,
            )
            # HEA-332: one observation per call, so an offloaded filtered page keeps "filtered".
            outcome = "text" if text_chars else ("filtered" if acquired.outcome == "filtered" else "not_shown")
        observation = replace(
            observation,
            outcome=outcome,
            text_chars=text_chars,
            link_count=link_count,
        )
        if tool in {"browser_read", "browser_open"}:
            for page_url in (acquired.requested_url, state.url):
                normalized_url = navigation_url(page_url)
                scope.unresolved_open_failures.pop(normalized_url, None)
                scope.unavailable_pages.discard(normalized_url)
        return ToolResult(body)
    except BaseException:
        observation = replace(
            observation,
            outcome="filtered" if observation.outcome == "filtered" else "failed",
            text_chars=0,
            link_count=0,
        )
        raise
    finally:
        if scope is not None:
            scope.page_observations.append(observation)


def _with_live_control_states(controls: list[str], states: dict[str, str]) -> list[str]:
    """HEA-416: replace markup checked/selected state with the live state of listed controls."""
    updated = []
    for line in controls:
        for control_id, state in states.items():
            marker = f"(use ID {control_id})"
            if marker in line and line.startswith(("input checkbox ", "input radio ", "select ")):
                line = line.split(marker, 1)[0] + marker + (f" {state}" if state else "")
                break
        updated.append(line)
    return updated


class BrowserOpenTool(Tool):
    @property
    def name(self) -> str:
        return "browser_open"

    @property
    def description(self) -> str:
        return "Open a web page in Hearth's browser."  # HEA-643: "read-only" made the model say it can't click.

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}

    async def execute(self, url: str) -> ToolResult:
        return await _execute_page_tool("browser_open", url=url)


class BrowserReadTool(Tool):
    @property
    def name(self) -> str:
        return "browser_read"

    @property
    def description(self) -> str:
        return "Read visible text from the current browser page (length-capped)."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    async def execute(self) -> ToolResult:
        return await _execute_page_tool("browser_read")


class BrowserExtractTool(Tool):
    @property
    def name(self) -> str:
        return "browser_extract"

    @property
    def description(self) -> str:
        return "Extract text from the current page using a CSS selector or substring query."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Substring to find in visible text"},
                "selector": {"type": "string", "description": "Simple CSS selector (#id, .class, tag)"},
            },
        }

    async def execute(self, query: str = "", selector: str = "") -> ToolResult:
        return await _execute_page_tool("browser_extract", query=query, selector=selector)


class BrowserFindLinksTool(Tool):
    @property
    def name(self) -> str:
        return "browser_find_links"

    @property
    def description(self) -> str:
        return "List http(s) links on the current browser page (href and label, capped)."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    async def execute(self) -> ToolResult:
        return await _execute_page_tool("browser_find_links")


def _extract_fragment(html: str, text: str, *, query: str, selector: str) -> tuple[str, str]:
    """Return the selected fragment and its page text for the observation."""
    q = (query or "").strip()
    sel = (selector or "").strip()
    if sel:
        if sel.startswith("#"):
            pattern = re.compile(
                rf'(?is)<[^>]+id=["\']{re.escape(sel[1:])}["\'][^>]*>(.*?)</[^>]+>'
            )
        elif sel.startswith("."):
            pattern = re.compile(
                rf'(?is)<[^>]+class=["\'][^"\']*{re.escape(sel[1:])}[^"\']*["\'][^>]*>(.*?)</[^>]+>'
            )
        else:
            pattern = re.compile(
                rf"(?is)<{re.escape(sel)}[^>]*>(.*?)</{re.escape(sel)}>"
            )
        match = pattern.search(html or "")
        if match:
            fragment = visible_text_from_html(match.group(0))
            return fragment, browser_source_text(fragment)
    if q:
        low = (text or "").lower()
        needle = q.lower()
        idx = low.find(needle)
        if idx >= 0:
            start = max(0, idx - 80)
            end = min(len(text), idx + len(q) + 120)
            return text[start:end].strip(), browser_source_text(text)[start:end].strip()
    if not q and not sel:
        return (text or "").strip(), browser_source_text(text).strip()
    return "", ""


def browser_tools() -> list[Tool]:
    tools: list[Tool] = [
        BrowserOpenTool(),
        BrowserReadTool(),
        BrowserExtractTool(),
        BrowserFindLinksTool(),
    ]
    if nb_browser_actions_enabled():
        from hearth_nb.browser.actions import BrowserClickTool, BrowserFillTool, BrowserSubmitTool

        tools.extend([BrowserClickTool(), BrowserFillTool(), BrowserSubmitTool()])
    return tools


__all__ = ["_BROWSER_TOOL_NAMES", "browser_tools"]
