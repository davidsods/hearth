"""Browser backends: fake for tests/eval and optional Playwright on macOS (HEA-227)."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os

import re
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import ExitStack, suppress
from contextvars import Context
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from unicodedata import category
from urllib.parse import urljoin, urlparse, urlsplit
from uuid import uuid4

from hearth_nb.approvals_store import _plan_hash

logger = logging.getLogger(__name__)

# HEA-331: close() waits at most this long for a Playwright startup cancelled mid-start.
_PLAYWRIGHT_START_CLOSE_TIMEOUT_S = 30.0
_SCRIPT_REDIRECT = object()  # Unlike HTTP redirects, this hop has no goto response key.
from hearth_nb.browser.content import MAX_BROWSER_VISIBLE_TEXT_CHARS, browser_source_text, cap_browser_visible_text
from hearth_nb.browser.content import browser_display_url, safe_browser_url, sanitize_browser_text, wrap_browser_page_for_tool
from hearth_nb.browser.egress_log import log_browser_request_host
from hearth_nb.browser.evidence import (
    LINK_CLICK_MANY,
    PAGE_BOT_CHECK,
    PAGE_NO_BROWSER,
    PAGE_SENT_AWAY,
    PAGE_SIGN_IN,
    PAGE_TIMEOUT,
    BrowserToolName,
    PageObservation,
    PageOutcome,
    page_failure,
    visible_char_count,
)
from hearth_nb.browser.form_post import TakeoverFormPost
from hearth_nb.browser.long_page import MAX_FULL_TEXT_CHARS
from hearth_nb.browser.handoff import (
    CAPTCHA, SIGN_IN, SUBMIT, UNCLEAR_STEP, control_barrier, is_bot_check, is_sign_in_path, navigation_barrier,
    page_barrier, reading_barrier,
)
from hearth_nb.browser.named_click import ClickOption
from hearth_nb.browser.page_scripts import SCRIPT_WAIT_SECONDS, is_placeholder
from hearth_nb.browser.plain_open import (
    READER_MAX_HTML_CHARS,
    chromium_missing,
    fetch_without_browser,
    reader_text_is_enough,
    reads_plainly_first,
)
from hearth_nb.browser.profile import (
    lock_signed_in_profile,
    new_ephemeral_browser_profile_dir,
    remove_ephemeral_browser_profile_dir,
)
from hearth_nb.browser.route_policy import (
    cancel_browser_download,
    close_unexpected_page,
    dispatch_browser_route,
    dispatch_takeover_route,
)
from hearth_nb.browser.scope import (
    MAX_REDIRECT_HOPS, NAMED_CONTROL_UNAVAILABLE, READ_ONLY_NAVIGATION_REFUSAL,
    BrowserHostScope, navigation_url,
)
from hearth_nb.browser.site_links import same_site
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.egress_hosts import host_from_https_url
from hearth_nb.flags import (
    flag_env_value,
    nb_browser_actions_enabled,
    nb_browser_confirm_handoff_enabled,
    nb_browser_form_controls_enabled,
    nb_browser_signed_in_profile_enabled,
)
from hearth_nb.settings import playwright_debugging_enabled
from hearth_nb.web_content_sanitize import PAGE_EMPTY_TOOL_ERROR, PAGE_FILTERED_TOOL_ERROR
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message

_TAKEOVER_IDLE_SECONDS = 300  # Match the browser-session hold.
_NAV_TIMEOUT_MS = 25_000
_NAV_RETRY_TIMEOUT_MS = 15_000
_MAX_PAGE_BYTES = 2_000_000
_MAX_PAGE_LINKS = 40
# HEA-658: look through the whole page for a name the user gave. The model still sees at most 40 links.
_MAX_NAMED_OPTIONS = 5000
_MAX_TITLE_CHARS = 300
_MAX_CONFIRM_TEXT_CHARS = 500

_TEST_BACKEND: BrowserBackend | None = None
PROFILE_BUSY = "TOOL_ERROR: The Hearth browser profile is in use. Quit the sign-in window or retry after the other browser task."
PROFILE_UNAVAILABLE = "TOOL_ERROR: The Hearth browser profile could not be opened securely."
PROFILE_DEBUG_DISABLED = "TOOL_ERROR: Turn off Playwright debugging before using the signed-in Hearth browser."


@dataclass(frozen=True)
class BrowserTableCsv:
    headers: tuple[str, ...]
    row_count: int
    csv_bytes: bytes


@dataclass
class BrowserPageState:
    url: str
    html: str = ""
    text: str = ""
    links: tuple[tuple[str, str], ...] | None = None  # None means extraction failed.
    # HEA-403: the document's own title (document.title); None when unavailable. Never shown to the model.
    title: str | None = None
    # HEA-421: page text past the capture limit, plus closed sections. "" once a local edit makes it stale.
    full_text: str = ""


def _navigation_timeout(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeout
    except ImportError:
        return False
    return isinstance(exc, PlaywrightTimeout)


def _redirect_chain_urls(response: Any) -> list[str]:
    request = response.request if response is not None else None
    if request is None:
        return []
    previous = request.redirected_from
    # One predecessor suffices to detect that Chromium followed a redirect.
    return [previous.url, request.url] if previous is not None else [request.url]


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        self._href = None
        self._parts = []
        for key, value in attrs:
            if key.lower() == "href" and value:
                self._href = value.strip()
                break

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._href:
            text = " ".join("".join(self._parts).split())
            self.links.append((self._href, text))
            self._href = None
            self._parts = []


class _TitleParser(HTMLParser):
    """First HTML-namespace <title>, like document.title: not inside <svg>, <iframe> or <template>."""

    _OPAQUE = frozenset({"svg", "iframe", "template", "noscript"})

    def __init__(self) -> None:
        super().__init__()
        self.title: str | None = None
        self._opaque = 0
        self._in_title = False
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self._OPAQUE:
            self._opaque += 1
        elif tag == "title" and self.title is None and not self._opaque:
            self._in_title = True
            self._parts = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self._OPAQUE:
            self._opaque = max(0, self._opaque - 1)
        elif tag == "title" and self._in_title:
            self._in_title = False
            self.title = " ".join("".join(self._parts).split())


# HEA-421: text a user could reveal with one click, read without clicking so the page never changes.
_COLLAPSED = r"""limit => {
    const shown = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
    const words = el => {
        const copy = el.cloneNode(true);
        copy.querySelectorAll('script,style,template,noscript,input,textarea,select').forEach(x => x.remove());
        return (copy.textContent || '').replace(/\s+/g, ' ').trim();
    };
    const out = [];
    let size = 0;
    const add = (label, body) => {
        const line = (words(label) + ': ' + body).slice(0, 4000);
        if (body && size + line.length <= limit) { out.push(line); size += line.length; }
    };
    for (const box of document.querySelectorAll('details:not([open])')) {
        const label = box.querySelector(':scope > summary');
        if (label && shown(label)) add(label, words(box).slice(words(label).length).trim());
    }
    for (const label of document.querySelectorAll('[aria-expanded="false"][aria-controls]')) {
        const panel = document.getElementById(label.getAttribute('aria-controls'));
        if (panel && shown(label) && !shown(panel)) add(label, words(panel));
    }
    return out;
}"""


def document_title_from_html(html: str) -> str | None:
    parser = _TitleParser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # noqa: BLE001 — a malformed page just has no structured title
        return None
    return (parser.title or "")[:_MAX_TITLE_CHARS] or None


def visible_text_from_html(html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return cap_browser_visible_text(text)


def extract_links(url: str, html: str) -> list[tuple[str, str]]:
    parser = _LinkParser()
    parser.feed(html or "")
    out: list[tuple[str, str]] = []
    for href, label in parser.links:
        if not href or href.startswith("#"):
            continue
        absolute = urljoin(url, href)
        parsed = urlparse(absolute)
        if parsed.scheme not in {"http", "https"}:
            continue
        out.append((absolute, label))
    return out


class BrowserBackend(ABC):
    page: BrowserPageState | None = None

    @abstractmethod
    async def open_url(self, url: str, *, tool: str, scope: BrowserHostScope) -> BrowserPageState | str:
        ...

    @abstractmethod
    async def close(self) -> None:
        ...


class FakeBrowserBackend(BrowserBackend):
    def __init__(self, *, fixtures: dict[str, str] | None = None, post_blocks: int = 0) -> None:
        self._fixtures = dict(fixtures or {})
        self._post_blocks = post_blocks
        self.page: BrowserPageState | None = None

    async def open_url(self, url: str, *, tool: str, scope: BrowserHostScope) -> BrowserPageState | str:
        if self._post_blocks:
            self._post_blocks -= 1
            return READ_ONLY_NAVIGATION_REFUSAL
        err = scope.note_open(url, tool=tool)
        if err:
            return err
        if not scope.allow_top_level_request(url):
            scope.finish_open(success=False)
            return page_fetch_failed_tool_message(url)
        scope.finish_open(success=True)
        host = host_from_https_url(url)
        if host:
            log_browser_request_host(tool, host)
        html = ""
        for key, body in self._fixtures.items():
            if key and key in url:
                html = body
                break
        if not html:
            html = f"<html><body><p>No fixture for {url}</p></body></html>"
        text = visible_text_from_html(html)
        try:
            links = tuple(extract_links(url, html)[:_MAX_PAGE_LINKS])
        except Exception:  # noqa: BLE001
            links = None
        self.page = BrowserPageState(
            url=url, html=html, text=text, links=links, title=document_title_from_html(html)
        )
        return self.page

    async def close(self) -> None:
        self.page = None


_ACTION_DOM = r"""(doc, {target, expected, kind, value}) => {
    const nodes = doc.querySelectorAll(target);
    if (doc !== document || nodes.length !== 1) return null;
    const el = nodes[0], form = el.form || el.closest('form');
    const submitter = el.form && el.type === 'submit' ? el : null;
    const url = new URL(submitter?.hasAttribute('formaction') ? submitter.formAction : form?.action ?? el.href ?? doc.URL, doc.baseURI);
    const method = (submitter?.getAttribute('formmethod') || form?.method || 'GET').toUpperCase();
    const fields = form ? [...new FormData(form, submitter || undefined)] : [];
    if (fields.some(([, v]) => typeof v !== 'string')) return null;
    const ids = doc.__hearthTargets ??= {next: 0, elements: new WeakMap()};
    if (!ids.elements.has(el)) ids.elements.set(el, ++ids.next);
    const facts = {page: doc.URL, origin: location.origin, html: doc.documentElement.outerHTML,
        tag: el.localName, attrs: [...el.attributes].map(a => [a.name, a.value]),
        id: ids.elements.get(el), href: el.href || null, checked: el.checked ?? null,
        radios: !el.form && el.type === 'radio' && el.name ? [...doc.querySelectorAll('input[type=radio]')]
            .filter(peer => !peer.form && peer.name === el.name).map(peer => peer.checked) : null,
        label: el.labels?.[0]?.textContent || (['a','button'].includes(el.localName) ? el.textContent : '') || '',
        form: form ? [url.href, method, [...form.elements].flatMap(f =>
            Array.from(f.selectedOptions || [f], item => [f.name, item.value ?? '', f.checked ?? null]))] : null, fields};
    if (!expected) return facts;
    if (JSON.stringify(facts) !== JSON.stringify(expected) || el.matches(':disabled')) return null;
    if (kind === 'fill') {
        if (!el.name || el.readOnly || !['text','search','email','tel','url','textarea'].includes(el.type)) return null;
        if (Object.assign(el.cloneNode(), {value}).value !== value) return null;
        return Reflect.set(el, 'value', value);
    }
    if (kind === 'click' && el.localName === 'input' && ['checkbox','radio'].includes(el.type)) {
        el.click();
        return true;
    }
    return null;
}"""


# HEA-292: only rendered, visible elements; hidden textContent never reaches the model.
_VISIBLE_DOM = r"""([kind, limit, signedIn]) => {
    const excluded = 'head,script,style,template,noscript,[hidden],[aria-hidden="true"]';
    function hidden(el) {
        const style = getComputedStyle(el);
        return el.matches(excluded) || style.display === 'none' ||
            style.visibility !== 'visible' || style.opacity === '0' ||
            style.contentVisibility === 'hidden';
    }
    function shown(el) {
        if (!el.getClientRects().length) return false;
        for (let node = el; node; node = node.parentElement || node.getRootNode().host) {
            if (node.nodeType === Node.ELEMENT_NODE && hidden(node)) return false;
        }
        return true;
    }
    function visibleText(root) {
        const range = document.createRange();
        let text = '';
        function collect(node) {
            if (node.nodeType === Node.TEXT_NODE) {
                range.selectNodeContents(node);
                if (range.getClientRects().length) text += node.data;
            } else if (node.nodeType === Node.ELEMENT_NODE && !hidden(node)) {
                for (const child of node.childNodes) collect(child);
            }
        }
        collect(root);
        return text.replace(/\s+/g, ' ').trim();
    }
    const out = [];
    if (kind === 'links') {
        for (const anchor of document.querySelectorAll('a[href]')) {
            const href = anchor.href;
            if (typeof href !== 'string' || !/^https?:[/][/]/.test(href) || !shown(anchor)) continue;
            out.push([href, visibleText(anchor).slice(0, 200)]);
            if (out.length === limit) break;
        }
        return out;
    }
    for (const el of document.querySelectorAll('input,textarea,select,button')) {
        const fields = name => el.getAttribute(name) || '';
        const type = fields('type').toLowerCase();
        if (kind === 'form') {
            if (!shown(el) || el.matches(':disabled')) continue;
            const label = fields('aria-label') || [...(el.labels || [])].filter(shown).map(visibleText).join(' ')
                || (el.localName === 'button' ? visibleText(el) : '');
            if (!label || label.length > 120) continue;
            if (el.type === 'select-one' && signedIn) {
                out.push(`Dropdown "${label}"`);
            } else if (el.type === 'select-one') {
                const options = [...el.options].filter(opt => !opt.matches(':disabled') &&
                    !opt.closest('[hidden],[aria-hidden="true"]') && getComputedStyle(opt).visibility === 'visible' &&
                    getComputedStyle(opt).display !== 'none');
                out.push(`Dropdown "${label}" (options: ${options.slice(0, 10).map(opt => opt.label.slice(0, 80)).join(', ')})`);
            } else if (['checkbox', 'radio', 'date'].includes(el.type)) {
                out.push(`${el.type} "${label}"`);
            } else if (el.localName === 'button' && ['next', 'continue'].includes(label.toLowerCase())) {
                out.push(`Step button "${label}"`);
            }
            if (out.length === 8) break;
            continue;
        }
        if (type === 'hidden' || el.disabled || !/^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(el.id) || !shown(el)) continue;
        const label = fields('aria-label') || fields('name') || el.id;
        let state = '';
        if (el.localName === 'input' && (type === 'checkbox' || type === 'radio')) {
            state = el.checked ? ' checked' : ' unchecked';
        } else if (el.localName === 'select') {
            const opt = el.selectedOptions && el.selectedOptions[0];
            if (opt && shown(opt)) state = ' selected: ' + visibleText(opt).slice(0, 80);
        }
        out.push(`${el.localName} ${type} ${label.slice(0, 80)} (use ID ${el.id})${state}`);
    }
    return out;
}"""


_CONTROL_STATE = r"""([target, signedIn]) => {
    const choice = el => el.localName === 'input'
        && ['checkbox', 'radio'].includes((el.getAttribute('type') || '').toLowerCase());
    const shown = el => {
        const excluded = 'head,script,style,template,noscript,[hidden],[aria-hidden="true"]';
        for (let node = el; node; node = node.parentElement || node.getRootNode().host) {
            if (node.nodeType !== Node.ELEMENT_NODE) continue;
            const style = getComputedStyle(node);
            if (node.matches(excluded) || style.display === 'none' || style.visibility !== 'visible'
                || style.opacity === '0' || style.contentVisibility === 'hidden') return false;
        }
        return el.getClientRects().length > 0;
    };
    let nodes;
    try { nodes = document.querySelectorAll(target); } catch (e) { return null; }
    if (nodes.length !== 1) return null;
    const el = nodes[0];
    if (!choice(el) || el.closest('[hidden],[aria-hidden="true"]') || el.type === 'hidden') return null;
    if (signedIn && !shown(el)) return null;
    // HEA-526: the page text names every choice, so say by name which ones are selected.
    // Signed-in pages are private: use control IDs there, not page labels.
    const labels = o => [...(o.labels || [])].filter(shown);
    const safeId = o => /^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(o.id) ? o.id : '';
    const name = o => signedIn ? safeId(o) : (labels(o).map(l => l.innerText).join(' ')
        || o.getAttribute('aria-label') || safeId(o)).replace(/\s+/g, ' ').trim().slice(0, 80);
    // A styled choice can hide its native box and show only the label.
    const choices = [...document.querySelectorAll('input')].filter(o => o.form === el.form && choice(o)
        && (shown(o) || !signedIn && labels(o).length));
    const listed = choices.filter(name).slice(0, 10);
    return {checked: el.checked, choices: listed.map(o => [name(o), o.checked]), more: choices.length > listed.length};
}"""


_CHOICE_NOTE = (
    "Only choices marked Selected are in the draft. Leave out the Not selected ones when you say what it "
    "contains or add up a total."
)


_LIVE_CONTROL_STATES = r"""() => {
    const out = {};
    for (const el of document.querySelectorAll('input[id],select[id]')) {
        const type = (el.getAttribute('type') || '').toLowerCase();
        if (el.localName === 'input' && (type === 'checkbox' || type === 'radio')) {
            out[el.id] = el.checked ? 'checked' : 'unchecked';
        } else if (el.localName === 'select') {
            const opt = el.selectedOptions && el.selectedOptions[0];
            out[el.id] = opt ? 'selected: ' + (opt.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80) : '';
        }
    }
    return out;
}"""


# HEA-658: visible names of boxes and buttons, so a name the user gave can be matched to one of them.
_NAMED_CONTROLS = r"""limit => {
    const out = [];
    for (const el of document.querySelectorAll('input,button')) {
        const box = el.localName === 'input' && ['checkbox', 'radio'].includes(el.type);
        const button = el.localName === 'button' || ['button', 'submit', 'image', 'reset'].includes(el.type);
        if (!box && !button || el.matches(':disabled')) continue;
        const label = box ? el.labels?.[0] : null;
        if (![el, label].some(node => node?.getClientRects().length && getComputedStyle(node).visibility === 'visible')) continue;
        const text = (box ? label?.textContent : el.localName === 'button' ? el.textContent : el.value) || '';
        out.push([box ? 'box' : 'button', /^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(el.id) ? el.id : '',
            (text.trim() || el.getAttribute('aria-label') || el.getAttribute('alt') || '').slice(0, 200)]);
        if (out.length === limit) break;
    }
    return out;
}"""

# Keep node references in the current document. Never turn a label into a selector.
_LOCAL_NAMED_DOM = r"""([tick, limit, maxBytes]) => {
    const doc = document;
    const parent = el => el.assignedSlot || el.parentElement || el.getRootNode().host;
    function shown(el) {
        for (let node = el; node; node = parent(node)) {
            const css = getComputedStyle(node);
            if (css.display === 'none' || css.contentVisibility === 'hidden' || Number(css.opacity) === 0) return false;
        }
        return getComputedStyle(el).visibility === 'visible';
    }
    function* walk(root, slots = false) {
        const children = slots && root instanceof HTMLSlotElement
            ? [...root.children, ...root.assignedElements({flatten: true})] : root.children;
        for (const el of children) {
            yield el;
            if (el.shadowRoot) yield* walk(el.shadowRoot, slots);
            yield* walk(el, slots);
        }
    }
    function disabled(el) {
        if (el.matches(':disabled')) return true;
        for (let node = el; node; node = parent(node)) if (node.matches('[inert],[aria-disabled="true"]')) return true;
        return false;
    }
    function rendered(el) {
        const range = doc.createRange();
        function text(node) {
            if (node.nodeType === Node.TEXT_NODE) {
                const owner = node.assignedSlot || node.parentElement || node.getRootNode().host;
                if (!owner || !shown(owner)) return '';
                range.selectNodeContents(node);
                return [...range.getClientRects()].some(r => r.width && r.height) ? node.data : '';
            }
            if (!(node instanceof Element)) return '';
            if (node.localName === 'br') return ' ';
            const assigned = node instanceof HTMLSlotElement ? node.assignedNodes({flatten: true}) : [];
            const children = assigned.length ? assigned : (node.shadowRoot || node).childNodes;
            const content = [...children].map(text).join('');
            return getComputedStyle(node).display === 'block' ? ' ' + content + ' ' : content;
        }
        return text(el);
    }
    function scan() {
        if (doc !== document || !doc.body) throw Error('No current document');
        const nodes = [], rows = [];
        let budget = maxBytes;
        for (const el of walk(doc)) {
            const input = el instanceof HTMLInputElement;
            const kind = input && el.type === 'checkbox' ? 'checkbox' : tick ? '' :
                el instanceof HTMLButtonElement || input && ['button', 'reset', 'submit', 'image'].includes(el.type)
                    ? 'button' : input && el.type === 'radio' ? 'radio' : el.matches('a[href]') ? 'link' : '';
            if (!kind || !shown(el) || !el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}) ||
                ![...el.getClientRects()].some(r => r.width && r.height)) continue;
            const labels = [...(el.labels || [])].map(rendered);
            labels.push(input && kind === 'button' ? el.value : rendered(el));
            if (!labels.some(label => label?.trim())) labels.push(el.getAttribute('aria-label') || el.getAttribute('alt'));
            nodes.push(el);
            rows.push([kind, el.hasAttribute('id'), disabled(el), labels.filter(label => label?.trim())]);
            for (const label of labels) budget -= label?.length || 0;
            if (rows.length > limit || budget < 0) throw Error('Incomplete scan');
        }
        return {nodes, rows};
    }
    function nativePanel(el) {
        if (!(el instanceof HTMLButtonElement) || el.hasAttribute('command') ||
            !(el.type === 'button' || el.type === 'submit' && !el.form)) return null;
        const id = el.getAttribute('popovertarget'), root = el.getRootNode();
        if (!id || !(root === doc || root instanceof ShadowRoot && root.mode === 'open')) return null;
        const matches = [...root.querySelectorAll('[id]')].filter(node => node.id === id);
        const panel = matches.length === 1 ? matches[0] : null;
        return panel instanceof HTMLElement && panel === el.popoverTargetElement &&
            panel.hasAttribute('popover') && el.popoverTargetAction !== 'hide' ? panel : null;
    }
    function evidence(el) {
        const panel = tick ? null : nativePanel(el);
        const roots = [...walk(doc)].flatMap(node => node.shadowRoot ? [node.shadowRoot] : []);
        const html = doc.documentElement.outerHTML + roots.map(root => root.innerHTML).join('\n');
        const text = doc.body.innerText + roots.map(root => root.textContent).join('\n');
        const facts = (node, ownerOnly = false) => {
            const href = node.matches('a,area')
                ? node.getAttribute('href') ?? node.getAttributeNS('http://www.w3.org/1999/xlink', 'href') : null;
            return [
                ['type','name','id','autocomplete','aria-label','alt','title','value'].map(key => node.getAttribute(key)).join(' '),
                ownerOnly ? '' : [node.innerText ?? node.textContent, ...[...(node.labels || [])].map(label => label.textContent)].join(' '),
                [href === null ? '' : new URL(href, node.baseURI).href, node.form?.action,
                    node.matches('form') ? node.action : '', node.hasAttribute('formaction') ? node.formAction : ''].filter(Boolean),
            ];
        };
        const panelNodes = panel ? [...new Set([panel, ...(panel.shadowRoot ? walk(panel.shadowRoot, true) : []),
            ...walk(panel, true)])] : [];
        const supported = tick || !!panel && !panel.matches(':popover-open') &&
            !panelNodes.some(node => node.matches('iframe,frame,object,embed'));
        const submit = !tick && !!el.form && ['submit', 'image'].includes(el.type);
        const controls = [el, ...panelNodes];
        const owners = new Set(controls.map(node => node.form).filter(Boolean));
        const data = {url: doc.URL, html, text, supported, submit,
            controls: [...controls.map(node => facts(node)), ...[...owners].map(form => facts(form, true))]};
        if (JSON.stringify(data).length > maxBytes) throw Error('Incomplete safety evidence');
        return {data, panel};
    }
    const initial = scan();
    let live, el, proof;
    const state = () => tick ? el.checked : proof.panel.matches(':popover-open');
    const verified = () => doc === document && doc.URL === proof.data.url && el.isConnected &&
        (tick || nativePanel(el) === proof.panel && proof.panel.isConnected) && state();
    return ([op, index, first]) => {
        if (op === 'initial') return initial.rows;
        if (op === 'scan') return (live = scan()).rows;
        if (op === 'evidence') {
            el = live.nodes[index];
            if (el !== initial.nodes[first] || live.rows[index][1] || live.rows[index][2]) return null;
            return (proof = evidence(el)).data;
        }
        if (op === 'verify') return verified();
        try {
            const now = scan();
            if (JSON.stringify(now.rows) !== JSON.stringify(live.rows) ||
                now.nodes.some((node, i) => node !== live.nodes[i])) return now.rows;
            const fresh = evidence(el);
            if (!fresh.data.supported || fresh.panel !== proof.panel ||
                JSON.stringify(fresh.data) !== JSON.stringify(proof.data)) return 'handoff';
        } catch {
            return 'handoff';
        }
        if (!state()) el.click();
        return verified() ? 'verified' : 'uncertain';
    };
}"""


_NO_BROWSER = f"TOOL_ERROR: {PAGE_NO_BROWSER}"


# The limits apply before the isolated world returns any cell data to Python.
_TABLE_CSV_DOM = """(() => {
    const maxRows = 1001;  // Including the header.
    const maxColumns = 64;
    let remainingChars = 256000;
    let remainingNodes = 100000;
    const excluded = 'script,style,template,noscript,[hidden],[aria-hidden="true"]';
    const visible = el => !el.closest(excluded) && el.checkVisibility({
        opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true,
    }) && [...el.getClientRects()].some(rect => rect.width && rect.height);
    let table = null;
    for (const candidate of document.querySelectorAll('table')) {
        if (!visible(candidate)) continue;
        if (table) return null;
        table = candidate;
    }
    if (!table) return null;

    const range = document.createRange();
    function cellText(node) {
        if (--remainingNodes < 0) throw new Error('Table exceeds the node limit');
        if (node.nodeType === Node.TEXT_NODE) {
            range.selectNodeContents(node);
            if (![...range.getClientRects()].some(rect => rect.width && rect.height)) return '';
            remainingChars -= node.length;
            if (remainingChars < 0) throw new Error('Table exceeds the text limit');
            return node.data;
        }
        if (node.nodeType !== Node.ELEMENT_NODE || node.matches(excluded)) return '';
        const style = getComputedStyle(node);
        if (style.display === 'none' || style.visibility !== 'visible' ||
                style.opacity === '0' || style.contentVisibility === 'hidden') return '';
        if (node.localName === 'br') return ' ';
        let text = '';
        for (const child of node.childNodes) text += cellText(child);
        return style.display.startsWith('inline') ? text : ' ' + text + ' ';
    }

    const rows = [];
    let width;
    for (const row of table.rows) {
        if (!visible(row)) continue;
        if (rows.length === maxRows || !row.cells.length || row.cells.length > maxColumns) return null;
        width ??= row.cells.length;
        if (row.cells.length !== width) return null;
        const tag = rows.length ? 'td' : 'th';
        if (rows.length && row.parentElement.localName === 'thead') return null;
        const values = [];
        for (const cell of row.cells) {
            if (!visible(cell) || cell.localName !== tag || cell.colSpan !== 1 || cell.rowSpan !== 1) {
                return null;
            }
            values.push(cellText(cell));
        }
        rows.push(values);
    }
    return rows.length > 1 ? {url: document.URL, rows} : null;
})()"""


class TakeoverFormSetupError(RuntimeError):
    """The browser could not finish installing form submission protection."""


class PlaywrightBrowserBackend(BrowserBackend):
    async def perform_form_action(self, scope, kind, args) -> str:
        from hearth_nb.browser.form_controls import perform_form_control

        if (self.manual_control or not nb_browser_form_controls_enabled() or not self._inert or not self.page
                or self._primary_page_closed() or self.page.url != self._page.url):
            return "TOOL_ERROR: No current form is available on the requested page."
        html = await self._page.content()
        text = await self._page.inner_text("body")
        if step := page_barrier(self.page.url, html, text):
            return scope.stop(self.page.url, step, origin_only=True)
        if scope.handoff:
            return scope.handoff
        self._scope = None  # The form step and every edit stay in the inert document.
        result = await perform_form_control(self._page, scope, kind, args)
        if kind == "click" and not scope.handoff and not result.startswith("TOOL_ERROR:"):
            text = await self.capture_visible_text("body") if self.signed_in_profile else await self._page.inner_text("body")
            html = await self._page.content()
            if step := page_barrier(self.page.url, html, text):
                return scope.stop(self.page.url, step, origin_only=True)
            self.page = replace(self.page, text=cap_browser_visible_text(text), html=html, links=await self._capture_links(), full_text="")
            scope.note_page(self.page.url, (href for href, _ in self.page.links or ()))
        return result

    async def perform_local_action(self, kind, args, expected) -> bool:
        if self.manual_control or not self._inert or not self._action_doc or not nb_browser_actions_enabled():
            return False
        doc, identity = self._action_doc
        facts = await doc.evaluate(_ACTION_DOM, {"target": args["target"]})
        if ((self._scope and self._scope.handoff) or not facts
                or (identity, _plan_hash(facts)) != (expected.document_id, expected.revision)
                or page_barrier(facts["page"], facts["html"], visible_text_from_html(facts["html"]))):
            return False
        self._scope = None  # A local edit does not authorize any network request.
        completed = await doc.evaluate(_ACTION_DOM, {**args, "kind": kind, "expected": facts}) is True
        if completed and self.page:
            with suppress(Exception):
                if self.signed_in_profile:
                    text = await self.capture_visible_text("body")
                else:
                    text = await self._page.inner_text("body") or visible_text_from_html(self.page.html)
                    text = cap_browser_visible_text(text)
                # HEA-416: refresh the markup too, so browser_read lists the edited checked state.
                html = await self._page.content()
                self.page = replace(self.page, html=html, text=text, links=await self._capture_links(), full_text="")
        return completed

    async def action_snapshot(self, target: str):
        from hearth_nb.browser.actions import BrowserActionSnapshot, ElementSnapshot, FormSnapshot

        if self.manual_control or not self.page or self._primary_page_closed() or not self._inert:
            return None
        self._action_doc = self._action_doc or (await self._page.evaluate_handle("document"), uuid4().hex)
        doc, identity = self._action_doc
        facts = await doc.evaluate(_ACTION_DOM, {"target": target})
        if not facts or facts["page"] != self.page.url:
            return None
        form = facts["form"]
        element = ElementSnapshot(
            target, facts["tag"], tuple(map(tuple, facts["attrs"])),
            FormSnapshot(form[0], form[1], tuple((name, value) for name, value, _ in form[2])) if form else None,
            facts["label"], facts["href"],
        )
        return BrowserActionSnapshot(facts["page"], _plan_hash(facts), (element,), document_id=identity)

    async def perform_action(self, kind, args, expected) -> bool:
        if self.manual_control or self._action_doc is None:
            return False
        from hearth_nb.browser.actions import _page_host
        from hearth_nb.egress_proxy_client import browser_action_proxy
        doc, identity = self._action_doc
        facts = await doc.evaluate(_ACTION_DOM, {"target": args["target"]})
        if ((self._scope and self._scope.handoff) or not facts
                or (identity, _plan_hash(facts)) != (expected.document_id, expected.revision)):
            return False
        if kind == "submit" or facts["tag"] == "a" or page_barrier(
            facts["page"], facts["html"], visible_text_from_html(facts["html"])
        ):
            return False
        destination = facts["form"][0] if facts["form"] else facts["href"] or facts["page"]
        host, parsed = _page_host(destination), urlparse(destination)
        if parsed.scheme != "https" or parsed.port not in (None, 443) or not nb_browser_actions_enabled():
            return False
        with browser_action_proxy(host):
            self._scope = None  # Chromium cannot attach the grant to its subresource requests.
            return await doc.evaluate(_ACTION_DOM, {**args, "kind": kind, "expected": facts}) is True

    def __init__(self, *, signed_in: bool = False, takeover: bool = False) -> None:
        self._playwright: Any = None
        self._playwright_start: asyncio.Task[Any] | None = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self.page: BrowserPageState | None = None
        self._active_tool = "browser_open"
        self._scope: BrowserHostScope | None = None
        self._navigation_frame: Any = None
        self._pending_redirects: dict[Any, str] = {}
        self._script_navigation: Callable[[str], str] | None = None
        self._route_policy_installed = False
        self._popup_handler_installed = False
        self._primary_adopt_next_page = False
        self._profile_dir: Path | None = None
        self.signed_in_profile = signed_in
        self._profile_lock = ExitStack()
        self._action_doc = None
        self._named_document = None
        self._inert = False
        self._browser_missing = False
        self._reader_page = False  # HEA-654: today's reader supplied the current page.
        self._read_plainly: set[str] = set()  # Opening one of these again uses Chromium.
        self.takeover = takeover and signed_in
        self.manual_control = False
        self._page_cdp: Any = None
        self._manual_form_post: TakeoverFormPost | None = None
        self._manual_idle_timer: asyncio.TimerHandle | None = None
        self._manual_activity_binding = self._manual_activity_script = ""
        self._manual_origin = self._manual_entry_url = self._handback_url = ""

    @staticmethod
    async def _set_window_state(cdp: Any, state: str) -> None:
        window = await cdp.send("Browser.getWindowForTarget")
        await cdp.send("Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": {"windowState": state}})

    async def _watch_manual_activity(self) -> None:
        binding = self._manual_activity_binding = f"hearth_activity_{uuid4().hex}"
        self._page_cdp.on("Runtime.bindingCalled", self._manual_activity)
        await self._page_cdp.send("Page.enable")
        await self._page_cdp.send("Runtime.enable")
        await self._page_cdp.send("Runtime.addBinding", {"name": binding, "executionContextName": binding})
        result = await self._page_cdp.send("Page.addScriptToEvaluateOnNewDocument", {
            "worldName": binding,
            "source": f"""
                for (const type of ['keydown', 'pointerdown', 'pointermove', 'wheel']) {{
                    addEventListener(type, event => {{
                        if (event.isTrusted) globalThis[{binding!r}]('');
                    }}, {{capture: true, passive: true}});
                }}
            """,
        })
        self._manual_activity_script = result["identifier"]

    async def _unwatch_manual_activity(self) -> None:
        binding, self._manual_activity_binding = self._manual_activity_binding, ""
        script, self._manual_activity_script = self._manual_activity_script, ""
        if not binding or self._page_cdp is None:
            return
        with suppress(Exception):
            self._page_cdp.remove_listener("Runtime.bindingCalled", self._manual_activity)
        if script:
            with suppress(Exception):
                await self._page_cdp.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": script})
        with suppress(Exception):
            await self._page_cdp.send("Runtime.removeBinding", {"name": binding})

    def _manual_activity(self, event: dict) -> None:
        timer = self._manual_idle_timer
        if (event["name"] == self._manual_activity_binding and timer is not None
                and asyncio.get_running_loop().time() < timer.when()):
            self._cancel_manual_idle_timer()
            self._arm_manual_idle_timer()

    def _arm_manual_idle_timer(self) -> None:
        loop = asyncio.get_running_loop()
        self._manual_idle_timer = loop.call_later(
            _TAKEOVER_IDLE_SECONDS, self._expire_manual_window, context=Context(),
        )

    def _cancel_manual_idle_timer(self) -> None:
        if timer := self._manual_idle_timer:
            timer.cancel()
            self._manual_idle_timer = None

    def _expire_manual_window(self) -> None:
        from hearth_nb.browser.takeover import forget_takeover

        self._manual_origin = ""
        forget_takeover(self)
        asyncio.get_running_loop().create_task(self._close_expired_window())

    async def _close_expired_window(self) -> None:
        try:
            await self.close()
        except Exception as exc:
            logger.warning("Could not close the idle browser window (%s)", type(exc).__name__)

    async def start_takeover(self, url: str, scope: BrowserHostScope) -> bool:
        if not self.takeover or await self._ensure_primary_page():
            return False
        canonical = navigation_url(url)
        if not scope.may_open_url(url)[0]:
            current = navigation_url(self._page.url)
            if not scope.may_open_url(current)[0]:
                return False
            canonical = canonical if urlsplit(canonical)[:2] == urlsplit(current)[:2] else current
        if not canonical.startswith("https://"):
            return False
        self.manual_control = True
        self._scope = self._action_doc = self.page = None
        self._pending_redirects = {}
        try:
            await self._page.goto("about:blank", wait_until="commit", timeout=_NAV_TIMEOUT_MS)
            self._manual_origin = urlsplit(canonical).netloc
            form_post = TakeoverFormPost(self._page_cdp)
            try:
                await form_post.install()
            except Exception:
                raise TakeoverFormSetupError from None
            self._manual_form_post = form_post
            with suppress(Exception):  # An unavailable activity hook must still leave the idle deadline in force.
                await self._watch_manual_activity()
            await self._page_cdp.send("Emulation.setScriptExecutionDisabled", {"value": False})
            for _ in range(MAX_REDIRECT_HOPS + 1):
                self._manual_entry_url = navigation_url(canonical)
                response = await self._page.goto(canonical, wait_until="commit", timeout=_NAV_TIMEOUT_MS)
                if response is None or not (canonical := self._pending_redirects.pop(response.request, None)):
                    break
            else:
                raise RuntimeError("Too many browser handoff redirects.")
            await self._set_window_state(self._page_cdp, "normal")
            await self._page.bring_to_front()
            self._arm_manual_idle_timer()
            return True
        except BaseException:
            self._manual_origin = ""
            self.manual_control = False
            await self.close()
            raise
        finally:
            self._manual_entry_url = ""

    async def finish_takeover(self) -> str:
        """Return a same-origin GET target after revoking manual access."""
        timer = self._manual_idle_timer
        if (not self._manual_origin or self._primary_page_closed()
                or (timer is not None and asyncio.get_running_loop().time() >= timer.when())):
            self._cancel_manual_idle_timer()
            raise RuntimeError("The Hearth browser window was closed.")
        location = urlsplit(url := self._page.url)
        path_url = navigation_url(location._replace(query="", fragment="").geturl())
        if (location.scheme != "https" or location.netloc != self._manual_origin or not path_url
                or browser_display_url(path_url) != path_url or navigation_barrier(url, signed_in_profile=True)):
            return ""
        self._manual_origin = ""
        self._cancel_manual_idle_timer()
        await self._unwatch_manual_activity()
        await self._page_cdp.send("Emulation.setScriptExecutionDisabled", {"value": True})
        if form_post := self._manual_form_post:
            self._manual_form_post = None
            with suppress(Exception):
                await form_post.close()
        await self._set_window_state(self._page_cdp, "minimized")
        self._handback_url = url
        self.manual_control = False
        return url

    render = False  # HEA-494: run the page's own scripts even when page actions are switched on; nothing acts on such a page

    async def _ensure(self) -> str | None:
        if self._browser_missing:
            return _NO_BROWSER
        if self._context is not None:
            await self._install_route_policy()
            return None
        if sys.platform != "darwin":
            return "TOOL_ERROR: Playwright browser requires macOS."
        try:
            from playwright.async_api import async_playwright  # type: ignore[import-not-found]
        except ImportError:
            self._browser_missing = True
            return _NO_BROWSER
        if self._playwright is None:
            if self.signed_in_profile:
                if playwright_debugging_enabled():
                    return PROFILE_DEBUG_DISABLED
                if self._profile_dir is None:
                    try:
                        self._profile_dir = self._profile_lock.enter_context(lock_signed_in_profile())
                    except BlockingIOError:
                        return PROFILE_BUSY
                    except (OSError, ValueError, TypeError, AttributeError):
                        return PROFILE_UNAVAILABLE
            else:
                if self._profile_dir is not None and not remove_ephemeral_browser_profile_dir(self._profile_dir):
                    return "TOOL_ERROR: Could not remove the previous browser profile."
                self._profile_dir = new_ephemeral_browser_profile_dir()
            from hearth_nb.http_egress import egress_http_proxy_url

            # HEA-331: keep the driver reachable if this turn is cancelled while start() runs,
            # so close() can still stop it before releasing the profile.
            start = asyncio.ensure_future(async_playwright().start())
            self._playwright_start = start
            self._playwright = await asyncio.shield(start)
            read_only = self.render or (self._scope is not None and not self._scope.edits_requested)
            self._inert = self.signed_in_profile or (nb_browser_actions_enabled() and not read_only)
            launch_kwargs: dict[str, object] = {
                "user_data_dir": str(self._profile_dir),
                "headless": not self.takeover,
                "viewport": {"width": 1280, "height": 720},
                "accept_downloads": False,
                "service_workers": "block",
                "java_script_enabled": self.takeover or not self._inert,
            }
            if self.signed_in_profile:
                launch_kwargs.update(
                    channel="chromium",
                    chromium_sandbox=True,
                    ignore_default_args=["--use-mock-keychain", "--password-store=basic"],
                    args=["--profile-directory=Default", "--disable-sync", "--disable-background-mode",
                          "--disable-session-crashed-bubble"],
                )
                if self.takeover:
                    launch_kwargs["args"].extend(["--disable-breakpad", "--disable-logging"])
            elif not self.takeover:
                # HEA-640: an on-disk profile holds shutdown for 10 seconds to save cookies that Hearth then deletes.
                launch_kwargs["args"] = ["--incognito"]
            proxy_url = egress_http_proxy_url()
            if proxy_url is not None:
                launch_kwargs["proxy"] = {"server": proxy_url}
            try:
                self._browser = await self._playwright.chromium.launch_persistent_context(
                    **launch_kwargs,
                )
            except Exception as exc:
                if not chromium_missing(exc):
                    raise
                self._browser_missing = True
            if self._browser_missing:
                return _NO_BROWSER
            self._context = self._browser
            await self._install_route_policy()
            stale_pages = list(self._context.pages)
            self._page = await self._new_primary_page()
            for page in stale_pages:
                if page is not self._page:
                    await close_unexpected_page(page, primary_page=self._page)
            await self._install_popup_page_handler()
        return None

    def _tool_name(self) -> str:
        return self._active_tool

    def _wire_page_handlers(self, page: Any) -> None:
        async def _on_download(download: Any) -> None:
            await cancel_browser_download(download)

        page.on("download", _on_download)
        if self.takeover:
            def _on_close(_: Any) -> None:
                if page is self._page:
                    # Chromium detaches the session when its page target closes.
                    self._page_cdp = None

            page.on("close", _on_close)

    async def _install_route_policy(self) -> None:
        if self._context is None or self._route_policy_installed:
            return

        async def _route(route: Any, request: Any) -> None:
            if origin := self._manual_origin:
                redirects = self._pending_redirects
                form_post = self._manual_form_post

                def active() -> bool:
                    timer = self._manual_idle_timer
                    return (self._pending_redirects is redirects and self._manual_origin == origin
                            and (timer is None or asyncio.get_running_loop().time() < timer.when()))

                return await dispatch_takeover_route(
                    route, request, page=self._page, origin=origin, entry_url=self._manual_entry_url,
                    record_redirect=redirects.__setitem__,
                    active=active,
                    consume_form_post=form_post.consume if form_post else None,
                )
            await dispatch_browser_route(
                route,
                request,
                scope=self._scope,
                tool=self._tool_name(),
                navigation_frame=self._navigation_frame,
                record_redirect=self._pending_redirects.__setitem__,
                scope_active=lambda scope=self._scope: self._scope is scope,
                primary_frame=getattr(self._page, "main_frame", None),
                signed_in_profile=self.signed_in_profile,
                block_scripts=self.takeover,  # Also cover frames in separate renderers.
                script_navigation=self._script_navigation,
            )

        async def _block_web_socket(route: Any) -> None:
            await route.close()

        await self._context.route_web_socket("**/*", _block_web_socket)
        await self._context.route("**/*", _route)
        self._route_policy_installed = True

    async def _install_popup_page_handler(self) -> None:
        if self._context is None or self._popup_handler_installed:
            return

        async def _on_page(page: Any) -> None:
            if self._primary_adopt_next_page:
                self._page = page
                self._wire_page_handlers(page)
                return
            await close_unexpected_page(page, primary_page=self._page)
            if page is not self._page:
                return
            self._wire_page_handlers(page)

        self._context.on("page", _on_page)
        self._popup_handler_installed = True

    async def _new_primary_page(self) -> Any:
        assert self._context is not None
        self._primary_adopt_next_page = True
        try:
            page = await self._context.new_page()
        finally:
            self._primary_adopt_next_page = False
        if self._page is not page:
            self._page = page
            self._wire_page_handlers(page)
        if self.takeover:
            # Toggle the override on the same CDP session that set it.
            self._page_cdp = await self._context.new_cdp_session(page)
            await self._page_cdp.send("Emulation.setScriptExecutionDisabled", {"value": True})
            await self._set_window_state(self._page_cdp, "minimized")
        return page

    def _primary_page_closed(self) -> bool:
        if self._page is None:
            return True
        is_closed = getattr(self._page, "is_closed", None)
        if callable(is_closed):
            try:
                return bool(is_closed())
            except Exception:  # noqa: BLE001
                return True
        return False

    async def _ensure_primary_page(self) -> str | None:
        boot = await self._ensure()
        if boot:
            return boot
        if self._context is None:
            return "TOOL_ERROR: browser_open failed (no context)"
        if self._primary_page_closed():
            await self._new_primary_page()
        return None

    @staticmethod
    def _looks_like_closed_page_error(exc: BaseException) -> bool:
        name = type(exc).__name__
        if name == "TargetClosedError":
            return True
        text = str(exc).lower()
        return "target closed" in text or "has been closed" in text

    def _confirm_handoff_enabled(self) -> bool:
        return nb_browser_confirm_handoff_enabled() and not (
            self.signed_in_profile or self.takeover or self.render or self._inert
        )

    async def _goto_with_recovery(self, url: str) -> Any:
        assert self._context is not None
        last_exc: BaseException | None = None
        timeout = _NAV_TIMEOUT_MS
        for _ in range(2):
            if self._primary_page_closed():
                await self._new_primary_page()
            assert self._page is not None
            cdp = None
            frame_id = None
            loaded = False
            requested = ""
            redirects = self._pending_redirects

            def committed(event: dict[str, Any]) -> None:
                nonlocal frame_id
                frame = event["frame"]
                if "parentId" not in frame and navigation_url(frame["url"]) == navigation_url(url):
                    frame_id = frame["id"]

            def document_ready(_event: dict[str, Any]) -> None:
                nonlocal loaded
                if frame_id is not None:
                    loaded = True

            def navigation_requested(event: dict[str, Any]) -> None:
                nonlocal requested
                if event["frameId"] == frame_id:
                    requested = ""
                    if not loaded and event["reason"] == "scriptInitiated" and event["disposition"] == "currentTab":
                        requested = event["url"]

            def intercept(destination: str) -> str:
                nonlocal requested
                # Match the routed GET against Chromium's navigation intent. The
                # route always aborts; only the outer redirect loop can fetch it.
                if requested and destination == navigation_url(requested) and _SCRIPT_REDIRECT not in redirects:
                    redirects[_SCRIPT_REDIRECT] = requested
                    requested = ""
                    return "blockedbyclient"
                return "aborted" if loaded else "blockedbyclient"

            try:
                if not (self._inert or self.takeover or self.render) and flag_env_value(
                    "HEARTH_NB_BROWSER_SCRIPT_REDIRECT_ENABLED"
                ):
                    cdp = await self._context.new_cdp_session(self._page)
                    cdp.on("Page.frameNavigated", committed)
                    cdp.on("Page.domContentEventFired", document_ready)
                    cdp.on("Page.frameRequestedNavigation", navigation_requested)
                    await cdp.send("Page.enable")
                    self._script_navigation = intercept
                self._navigation_frame = self._page.main_frame
                return await self._page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=timeout,
                )
            except Exception as exc:  # noqa: BLE001
                if _SCRIPT_REDIRECT in redirects:
                    return None
                last_exc = exc
                if self._scope and self._scope.handoff and self._confirm_handoff_enabled():
                    raise
                if _navigation_timeout(exc) and timeout == _NAV_TIMEOUT_MS and self._scope and self._scope.allow_retry(url):
                    timeout = _NAV_RETRY_TIMEOUT_MS
                    continue
                if not self._looks_like_closed_page_error(exc):
                    raise
            finally:
                self._navigation_frame = None
                self._script_navigation = None
                if cdp is not None:
                    with suppress(Exception):  # Chromium may have closed the page.
                        await cdp.detach()
        assert last_exc is not None
        raise last_exc

    async def open_url(self, url: str, *, tool: str, scope: BrowserHostScope) -> BrowserPageState | str:
        if self.manual_control:
            return "TOOL_ERROR: The user has control of the Hearth browser."
        handback_url, self._handback_url = self._handback_url, ""
        self._action_doc = None  # Navigation invalidates the previous document handle.
        self._named_document = None
        self._active_tool = tool
        self._scope = scope
        success = False
        dialog_context = None
        current = url

        async def on_dialog(dialog: Any) -> None:
            # A listener replaces Playwright's defaults for every dialog type.
            try:
                if dialog.type in {"confirm", "prompt"} and dialog.page is self._page and not scope.handoff:
                    text = " ".join(sanitize_browser_text(scope.mask_filled(dialog.message)).split())
                    quoted = json.dumps(
                        cap_browser_visible_text(text, limit=_MAX_CONFIRM_TEXT_CHARS),
                        ensure_ascii=False,
                    )
                    # Stop before dismissing so resumed page scripts can't advance the task.
                    kind = "prompt" if dialog.type == "prompt" else "confirmation"
                    scope.stop(
                        current,
                        f'I dismissed a website {kind}. The untrusted site text was {quoted}. '
                        'How would you like to proceed?',
                    )
            finally:
                await dialog.dismiss()

        try:
            if scope.note_open(url, tool=tool):
                return page_fetch_failed_tool_message(url)
            if self._context is None and url not in self._read_plainly and reads_plainly_first(scope):
                state = await self._open_with_reader(url, tool=tool, scope=scope)
                if state is not None:
                    success = isinstance(state, BrowserPageState)
                    return state
            self._reader_page = False
            boot = await self._ensure_primary_page()
            if boot == _NO_BROWSER:
                state = await self._open_without_browser(url, tool=tool, scope=scope)
                success = isinstance(state, BrowserPageState)
                return state
            if boot:
                return boot
            if self._confirm_handoff_enabled():
                dialog_context = self._context
                dialog_context.on("dialog", on_dialog)
            for hop in range(MAX_REDIRECT_HOPS + 1):
                if hop == 0 and current == handback_url == self._page.url:
                    break
                self._pending_redirects = {}
                previous_page = self._page
                previous_url = previous_page.url
                response = await self._goto_with_recovery(current)
                if scope.handoff:
                    return scope.handoff
                script_target = self._pending_redirects.get(_SCRIPT_REDIRECT)
                if script_target is not None and not same_site(current, script_target):
                    destination = safe_browser_url(scope.mask_filled(script_target))
                    scope.open_failure = f"The page tried to open a different site, {destination}, so I stopped."
                    return page_fetch_failed_tool_message(url)
                if response is None and script_target is None:
                    if (
                        hop == 0 and self.page is not None and self._page is previous_page
                        and scope.is_fragment_navigation(previous_url, self._page.url)
                    ):
                        break
                    return page_fetch_failed_tool_message(url)
                target = script_target
                if response is not None:
                    if scope.actions_enabled and response.status in {401, 407}:
                        return scope.stop(current, SIGN_IN)
                    if scope.actions_enabled and response.status in {403, 429}:
                        if step := page_barrier(current, await self._page.content(), await self._page.inner_text("body")):
                            return scope.stop(current, step)
                    if not scope.note_redirect_chain(_redirect_chain_urls(response)):
                        return page_fetch_failed_tool_message(url)
                    if response.status >= 400:
                        if response.status in {403, 429, 503} and is_bot_check(
                            await self._page.inner_text("body"), await self._page.content(),
                        ):
                            if scope.actions_enabled:
                                return scope.stop(current, CAPTCHA)
                            scope.open_failure = PAGE_BOT_CHECK
                        else:
                            scope.open_failure = page_failure(response.status)
                        return page_fetch_failed_tool_message(url)
                    # A retry may have replaced the request initially sent by goto.
                    target = target or self._pending_redirects.get(response.request)
                if target is None:
                    break
                if (scope.actions_enabled or self.signed_in_profile) and (step := navigation_barrier(
                    target, signed_in_profile=self.signed_in_profile, reading=scope.reading,
                )):
                    return scope.stop(target, step)
                if is_sign_in_path(urlsplit(target).path) and not is_sign_in_path(urlsplit(url).path):
                    scope.open_failure = PAGE_SIGN_IN
                    return page_fetch_failed_tool_message(url)
                if hop == MAX_REDIRECT_HOPS or not scope.allow_redirect_hop(current, target, tool=tool):
                    return page_fetch_failed_tool_message(url)
                current = target

            assert self._page is not None
            await self._wait_for_scripts(current, scope=scope)
            if scope.handoff:
                return scope.handoff
            html = await self._page.content()
            if self._page.url.startswith("chrome-error:") or READ_ONLY_NAVIGATION_REFUSAL in html[:500]:
                scope.open_failure = PAGE_SENT_AWAY
                return page_fetch_failed_tool_message(url)
            if len(html.encode("utf-8", errors="ignore")) > _MAX_PAGE_BYTES:
                html = html[:_MAX_PAGE_BYTES]
            full_text = ""
            if self.signed_in_profile:
                text = await self.capture_visible_text("body")
            else:
                full_text = str(await self._page.inner_text("body") or visible_text_from_html(html))
                text = cap_browser_visible_text(full_text)
            final_url = str(self._page.url or current)
            if is_bot_check(text):
                if scope.actions_enabled:
                    return scope.stop(final_url, CAPTCHA)
                scope.open_failure = PAGE_BOT_CHECK
                return page_fetch_failed_tool_message(url)
            links = await self._capture_links()
            try:
                title = " ".join(str(await self._page.title() or "").split())[:_MAX_TITLE_CHARS] or None
            except Exception:  # noqa: BLE001
                title = None
            if scope.handoff:
                return scope.handoff
            if full_text and scope.actions_enabled:
                full_text = await self._with_collapsed_text(full_text)
            if dialog_context is not None and scope.handoff:
                return scope.handoff
            self.page = BrowserPageState(
                url=final_url, html=html, text=text, links=links, title=title, full_text=full_text[:MAX_FULL_TEXT_CHARS],
            )
            success = True
            return self.page
        except Exception as exc:  # noqa: BLE001
            if dialog_context is not None and scope.handoff:
                return scope.handoff
            if _navigation_timeout(exc):
                scope.open_failure = PAGE_TIMEOUT
            return page_fetch_failed_tool_message(url)
        finally:
            if dialog_context is not None:
                dialog_context.remove_listener("dialog", on_dialog)
            self._pending_redirects = {}
            scope.finish_open(success=success)
            if not success:
                self.page = None
                if not (self.takeover and scope.takeover_url):
                    await self._blank_page()

    async def _open_without_browser(self, url: str, *, tool: str, scope: BrowserHostScope) -> BrowserPageState | str:
        """HEA-608: read the page the ordinary way. Edits, sign-ins and page scripts need the real browser."""
        if self.signed_in_profile:
            scope.open_failure = PAGE_NO_BROWSER
            return page_fetch_failed_tool_message(url)
        fetched = await fetch_without_browser(url, tool=tool, scope=scope)
        if fetched is None:
            return page_fetch_failed_tool_message(url)
        final_url, html = fetched
        text = visible_text_from_html(html)
        if scope.actions_enabled and (step := reading_barrier(final_url, html, text, reading=scope.reading)[0]):
            return scope.stop(final_url, step)
        if is_bot_check(text):
            scope.open_failure = PAGE_BOT_CHECK
            return page_fetch_failed_tool_message(url)
        self.page = BrowserPageState(url=final_url, html=html, text=text, links=tuple(extract_links(final_url, html)))
        return self.page

    async def _open_with_reader(self, url: str, *, tool: str, scope: BrowserHostScope) -> BrowserPageState | str | None:
        """HEA-654: the page from today's reader, its HTTP error, or None when Chromium should open it."""
        from hearth_nb.watch.extract import main_text

        self._reader_page = True
        fetched = await fetch_without_browser(url, tool=tool, scope=scope, max_chars=READER_MAX_HTML_CHARS)
        if fetched is None and scope.open_failure != PAGE_NO_BROWSER:
            return page_fetch_failed_tool_message(url)
        if fetched is not None:
            final_url, html = fetched
            text, links = main_text(html, min_share=0.3), tuple(extract_links(final_url, html))
            if (
                reader_text_is_enough(html, text, " ".join(label for _, label in links), scope.request)
                and not is_bot_check(text)
                and not (scope.actions_enabled and reading_barrier(final_url, html, text, reading=scope.reading)[0])
            ):
                self._read_plainly.add(url)
                self.page = BrowserPageState(
                    url=final_url, html=html, text=cap_browser_visible_text(text), links=links[:_MAX_PAGE_LINKS],
                    title=document_title_from_html(html), full_text=text[:MAX_FULL_TEXT_CHARS],
                )
                return self.page
        # Chromium decides about sign-ins, robot checks and pages that need their scripts.
        scope.open_failure = ""
        scope.reopen_in_browser(url)
        return None

    @property
    def scripts_ran(self) -> bool:
        return not (self._inert or self._browser_missing or self._reader_page)

    async def _wait_for_scripts(self, document_url: str, *, scope: BrowserHostScope) -> None:
        """Give loading pages and opted-in same-document updates time to render."""
        if self._inert or "<script" not in (await self._page.content()).lower():
            return
        text = str(await self._page.inner_text("body") or "")
        changed_url = navigation_url(self._page.url)
        document_url = navigation_url(document_url)
        # A history update can leave the previous item visible until its data arrives.
        wait_for_update = (
            scope.reading and not self.signed_in_profile and not self.takeover
            and flag_env_value("HEARTH_NB_BROWSER_SAME_ORIGIN_DATA_ENABLED")
            and changed_url != document_url and urlsplit(changed_url)[:2] == urlsplit(document_url)[:2]
        )
        initial_text = text
        clock = asyncio.get_running_loop().time
        deadline = clock() + SCRIPT_WAIT_SECONDS
        while is_placeholder(text) or (wait_for_update and text == initial_text):
            remaining = deadline - clock()
            if remaining <= 0 or scope.handoff:
                return
            await asyncio.sleep(min(0.1, remaining))
            text = str(await self._page.inner_text("body") or "")

    async def _with_collapsed_text(self, text: str) -> str:
        """Add closed sections, such as FAQ answers, that have a visible heading (HEA-421)."""
        try:
            lines = await self._page.evaluate(_COLLAPSED, MAX_BROWSER_VISIBLE_TEXT_CHARS)
        except Exception:  # Browser errors can include private page data.
            return text
        lines = [str(line) for line in lines] if isinstance(lines, list) else []
        return "\n".join([text.rstrip(), "", "Collapsed sections:", *lines]) if lines else text

    async def capture_visible_text(self, selector: str) -> str:
        """Extract rendered text from the inert main document, with no raw HTML fallback."""
        if not self._inert or not re.fullmatch(r"[.#]?[A-Za-z_][\w-]*", selector):
            return ""
        try:
            text = await self._page.evaluate(r"""([selector, limit]) => {
                const excluded = 'head,script,style,template,noscript,[hidden],[aria-hidden="true"]';
                function hidden(el) {
                    const style = getComputedStyle(el);
                    return el.matches(excluded) || style.display === 'none' ||
                        style.visibility !== 'visible' || style.opacity === '0' ||
                        style.contentVisibility === 'hidden';
                }
                const match = document.querySelector(selector);
                const root = match === document.documentElement ? document.body : match;
                if (!root || !document.body?.contains(root)) return '';
                for (let el = root; el; el = el.parentElement) if (hidden(el)) return '';
                const range = document.createRange();
                let text = '';
                function collect(node) {
                    if (text.length > limit) return;
                    if (node.nodeType === Node.TEXT_NODE) {
                        range.selectNodeContents(node);
                        if (range.getClientRects().length) text += node.data.slice(0, limit + 1 - text.length);
                    } else if (node.nodeType === Node.ELEMENT_NODE && !hidden(node)) {
                        const block = !getComputedStyle(node).display.startsWith('inline');
                        if (block || node.localName === 'br') text += '\n';
                        for (const child of node.childNodes) collect(child);
                        if (block) text += '\n';
                    }
                }
                collect(root);
                return text;
            }""", [selector, MAX_BROWSER_VISIBLE_TEXT_CHARS])
        except Exception:  # Browser errors can include private page data.
            return ""
        return cap_browser_visible_text(text)

    async def _visible_dom(self, kind: str) -> Any:
        """HEA-292: rendered link labels or control labels from the inert signed-in document."""
        if not self._inert or not (self.signed_in_profile or kind == "form" and nb_browser_form_controls_enabled()):
            return None
        try:
            return await self._page.evaluate(_VISIBLE_DOM, [kind, _MAX_PAGE_LINKS, self.signed_in_profile])
        except Exception:  # Browser errors can include private page data.
            return None

    async def visible_control_state(self, target: str) -> str:
        """State of a visible choice after a local click, and of the other visible ones, else ''."""
        if not self._page or self._primary_page_closed() or not isinstance(target, str):
            return ""
        try:
            state = await self._page.evaluate(_CONTROL_STATE, [target, bool(self.signed_in_profile)])
        except Exception:  # Browser errors can include private page data.
            return ""
        if not isinstance(state, dict):
            return ""
        text = f" {target} is {'checked' if state['checked'] else 'unchecked'}."
        # HEA-656: a lone choice is listed when its label says more than the ID already given.
        if not state["choices"] or not state["more"] and [name for name, _ in state["choices"]] == [target.removeprefix("#")]:
            return text
        lines = [f"{'Selected' if checked else 'Not selected'}: {name}" for name, checked in state["choices"]]
        if state["more"]:
            lines.append("There are other choices on the page that are not listed here.")
        # Labels are page text, so they stay inside the untrusted-page markers.
        shown = wrap_browser_page_for_tool(self._page.url, "\n".join(lines))
        if shown.startswith("TOOL_ERROR"):
            return text
        return f"{text}\n\n{shown}" + (f"\n\n{_CHOICE_NOTE}" if len(state["choices"]) > 1 or state["more"] else "")

    async def live_control_states(self) -> dict[str, str]:
        """HEA-416: live checked/selected state by control ID; markup does not reflect edits."""
        if not self._page or self._primary_page_closed():
            return {}
        try:
            states = await self._page.evaluate(_LIVE_CONTROL_STATES)
        except Exception:  # Browser errors can include private page data.
            return {}
        return {str(k): str(v) for k, v in states.items()} if isinstance(states, dict) else {}

    async def named_controls(self) -> list[ClickOption] | None:
        """HEA-658: boxes and buttons by visible name, or None when the page can't be read."""
        if not self._page or self._reader_page or self._primary_page_closed():
            return None
        scope = self._scope
        inspect_local = (scope and self._inert and not (
            self.manual_control or self.takeover or self.signed_in_profile or scope.named_control_tried or scope.handoff
        ) and scope.on_local_named_page(self._page.url))
        try:
            if scope and inspect_local:
                if self._named_document:
                    previous = self._named_document[0]
                    self._named_document = None
                    await previous.dispose()
                handle = await self._page.evaluate_handle(
                    _LOCAL_NAMED_DOM, [scope.tick_requested, _MAX_NAMED_OPTIONS, _MAX_PAGE_BYTES],
                )
                index = scope.note_local_controls(await handle.evaluate("run => run(['initial'])"))
                if index is None:
                    await handle.dispose()
                else:
                    self._named_document = (handle, index, scope)
            if scope and (scope.tick_requested or scope.named_control_note):
                return []
            return [ClickOption(kind, control, label) for kind, control, label in await self._page.evaluate(_NAMED_CONTROLS, _MAX_NAMED_OPTIONS)]
        except Exception:  # Browser errors can include private page data.
            if scope and inspect_local:
                scope.named_control_note = scope.stop(self._page.url, UNCLEAR_STEP)
                return []
            return None

    async def perform_named_control(self, scope: BrowserHostScope) -> str:
        page, state = self._page, self.current_page()
        if (not state or not self._inert or self._reader_page or self.manual_control or self.takeover or self.signed_in_profile
                or not scope.on_local_named_page(state.url) or not self._named_document):
            return f"TOOL_ERROR: {NAMED_CONTROL_UNAVAILABLE}"
        handle, first, owner = self._named_document
        if owner is not scope:
            return f"TOOL_ERROR: {NAMED_CONTROL_UNAVAILABLE}"

        async def run(*args):
            return await page.evaluate("([run, ...args]) => run(args)", [handle, *args])

        try:
            matches = scope.match_local_controls(await run("scan"))
            if len(matches) > 1:
                scope.failure = LINK_CLICK_MANY
                return f"TOOL_ERROR: {scope.failure}"
            proof = await run("evidence", matches[0], first) if matches else None
            if not proof or proof["url"] != state.url:
                return (f"TOOL_ERROR: {NAMED_CONTROL_UNAVAILABLE}" if scope.tick_requested
                        else scope.stop(state.url, UNCLEAR_STEP))
            # CDP can see closed author shadow roots, where DOM inspection cannot attest uniqueness or safety.
            cdp = await self._context.new_cdp_session(page)
            try:
                tree = (await cdp.send("DOM.getDocument", {"depth": -1, "pierce": True}))["root"]
                pending = [tree]
                while pending:
                    node = pending.pop()
                    if node.get("shadowRootType") == "closed":
                        return scope.stop(state.url, UNCLEAR_STEP)
                    pending.extend(node.get("children", ()))
                    pending.extend(node.get("shadowRoots", ()))
            finally:
                await cdp.detach()
        except Exception:  # The action has not started, and inspection could not finish.
            return scope.stop(state.url, UNCLEAR_STEP)
        if step := navigation_barrier(state.url, signed_in_profile=True) or page_barrier(
            state.url, proof["html"], proof["text"],
        ):
            return scope.stop(state.url, step)
        for identity, label, destinations in proof["controls"]:
            if step := (control_barrier(identity) or control_barrier(label)
                        or navigation_barrier("", identity, signed_in_profile=True)
                        or navigation_barrier("", label, signed_in_profile=True)
                        or next(filter(None, (navigation_barrier(url, signed_in_profile=True)
                                              or (UNCLEAR_STEP if urlsplit(url).scheme not in {"http", "https"} else "")
                                              for url in destinations)), "")):
                return scope.stop(state.url, step)
        if not proof.get("supported"):
            return scope.stop(state.url, SUBMIT if proof.get("submit") else UNCLEAR_STEP)
        if scope.handoff or self._page is not page or page.url != state.url or self.manual_control or not self._inert:
            return f"TOOL_ERROR: {NAMED_CONTROL_UNAVAILABLE}"
        self._scope = None  # The local action receives no network grant.
        scope.failure = "I couldn't verify the result of the browser action. I won't retry it."
        result = await run("act")
        if result == "handoff":
            scope.failure = ""
            return scope.stop(state.url, UNCLEAR_STEP)
        if isinstance(result, list):
            if len(scope.match_local_controls(result)) > 1:
                scope.failure = LINK_CLICK_MANY
            elif scope.tick_requested:
                scope.failure = NAMED_CONTROL_UNAVAILABLE
            else:
                scope.failure = ""
                return scope.stop(state.url, UNCLEAR_STEP)
        if result != "verified":
            return f"TOOL_ERROR: {scope.failure}"
        html, text = await page.content(), await page.inner_text("body")
        if await run("verify") is not True or self._page is not page or page.url != state.url:
            return f"TOOL_ERROR: {scope.failure}"
        self.page = replace(state, html=html, text=cap_browser_visible_text(text), full_text="")
        scope.failure = ""
        summary = f"{scope.local_named.name} is {'checked' if scope.tick_requested else 'open'}"
        scope.completed_actions.append(summary)
        return f"{summary}. No form was submitted."

    async def capture_visible_controls(self) -> list[str]:
        controls = await self._visible_dom("controls")
        return [str(item) for item in controls] if isinstance(controls, list) else []

    async def capture_form_controls(self) -> list[str]:
        controls = await self._visible_dom("form")
        return [str(item) for item in controls] if isinstance(controls, list) else []

    async def extract_table_csv(self) -> BrowserTableCsv | None:
        """Read a single visible table into memory for internal use."""
        if (os.environ.get("HEARTH_NB_BROWSER_TABLE_CSV_ENABLED") != "1"
                or self.manual_control or self.signed_in_profile or self._reader_page
                or self._browser_missing or (self._scope and self._scope.handoff)):
            return None
        state = self.current_page()
        if state is None:
            return None
        page = self._page
        try:
            session = await self._context.new_cdp_session(page)
            try:
                frames = await session.send("Page.getFrameTree")
                world = await session.send("Page.createIsolatedWorld", {
                    "frameId": frames["frameTree"]["frame"]["id"],
                })
                result = await session.send("Runtime.evaluate", {
                    "contextId": world["executionContextId"],
                    "returnByValue": True,
                    "expression": _TABLE_CSV_DOM,
                })
                if "exceptionDetails" in result:
                    return None
                snapshot = result["result"]["value"]
            finally:
                await session.detach()
        except Exception:  # Browser errors can include private page data.
            return None
        if (snapshot is None or snapshot["url"] != state.url or self._page is not page
                or self.current_page() is not state or self.manual_control
                or (self._scope and self._scope.handoff)):
            return None

        def csv_value(text: str) -> str:
            normalized = " ".join(text.split())
            for character in normalized:
                if character.isspace() or category(character) in {"Cc", "Cf"}:
                    continue
                return "'" + normalized if character in "=+-@" else normalized
            return normalized

        headers, *rows = [tuple(map(csv_value, row)) for row in snapshot["rows"]]
        if any(not header for header in headers) or len(set(headers)) != len(headers):
            return None
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(rows)
        try:
            csv_bytes = output.getvalue().encode("utf-8")
        except UnicodeEncodeError:
            return None
        return BrowserTableCsv(headers, len(rows), csv_bytes)

    async def _capture_links(self) -> tuple[tuple[str, str], ...] | None:
        if self.signed_in_profile:
            links = await self._visible_dom("links")
            if not isinstance(links, list):
                return None
            return tuple((str(href), str(label)) for href, label in links)
        try:
            session = await self._context.new_cdp_session(self._page)
            try:
                frames = await session.send("Page.getFrameTree")
                world = await session.send("Page.createIsolatedWorld", {
                    "frameId": frames["frameTree"]["frame"]["id"],
                })
                snapshot = await session.send("Runtime.evaluate", {
                    "contextId": world["executionContextId"],
                    "returnByValue": True,
                    "expression": """(limit => {
                        const links = [];
                        function collect(root) {
                            for (const anchor of root.querySelectorAll('a[href]')) {
                                const href = anchor.href;
                                if (typeof href !== 'string' || !/^https?:[/][/]/.test(href)) continue;
                                links.push([href, (anchor.textContent || '').trim().slice(0, 200)]);
                                if (links.length === limit) return;
                            }
                            for (const element of root.querySelectorAll('*')) {
                                if (element.shadowRoot) collect(element.shadowRoot);
                                if (links.length === limit) return;
                            }
                        }
                        collect(document);
                        return links;
                    })(%d)""" % (_MAX_NAMED_OPTIONS if self._scope and self._scope.click_by_name else _MAX_PAGE_LINKS),
                })
                if "exceptionDetails" not in snapshot:
                    return tuple((href, label) for href, label in snapshot["result"]["value"])
            finally:
                await session.detach()
        except Exception:  # noqa: BLE001
            pass
        return None

    def current_page(self) -> BrowserPageState | None:
        if self._browser_missing or self._reader_page:
            return self.page
        if self._primary_page_closed() or (self.page and self._page.url != self.page.url):
            self.page = None
        return self.page

    async def _blank_page(self) -> None:
        if self._primary_page_closed():
            return
        try:
            await self._page.goto("about:blank", timeout=_NAV_TIMEOUT_MS)
            if self._page.url == "about:blank":
                return
        except Exception:  # noqa: BLE001
            pass
        # Chromium can commit its error document while the blank navigation is pending.
        try:
            await self._page.close()
            await self._new_primary_page()
        except Exception:  # noqa: BLE001
            self._page = None

    async def _wait_despite_cancellation(
        self, task: asyncio.Future[Any]
    ) -> tuple[Any, asyncio.CancelledError | None, BaseException | None]:
        """Wait for a shielded task even if this task is cancelled.

        Returns (result, cancellation, error). Errors raised by the task are reported
        to the caller instead of being swallowed.
        """
        current = asyncio.current_task()
        cancellation: asyncio.CancelledError | None = None
        while True:
            try:
                return await asyncio.shield(task), cancellation, None
            except asyncio.CancelledError as exc:
                if task.done():
                    if task.cancelled():
                        return None, cancellation or exc, None
                    if current is not None and current.cancelling() > 0:
                        cancellation = cancellation or exc
                        current.uncancel()
                    break
                if current is not None and current.cancelling() > 0:
                    cancellation = exc
                    current.uncancel()
            except Exception as exc:  # noqa: BLE001
                return None, cancellation, exc
        try:
            return task.result(), cancellation, None
        except asyncio.CancelledError as exc:
            return None, cancellation or exc, None
        except Exception as exc:  # noqa: BLE001
            return None, cancellation, exc

    async def _startup_result_for_close(
        self, start: asyncio.Task[Any]
    ) -> tuple[Any, asyncio.CancelledError | None]:
        """Wait (bounded) for a cancelled startup so its driver can be stopped."""
        current = asyncio.current_task()
        cancellation: asyncio.CancelledError | None = None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _PLAYWRIGHT_START_CLOSE_TIMEOUT_S
        while not start.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait({start}, timeout=remaining)
            except asyncio.CancelledError as exc:
                if current is not None and current.cancelling() > 0:
                    cancellation = cancellation or exc
                    current.uncancel()
        if not start.done():
            # Startup hung: cancel the underlying task itself, not just a shield.
            start.cancel()
            grace = loop.time() + 1.0
            while not start.done() and loop.time() < grace:
                try:
                    await asyncio.wait({start}, timeout=max(grace - loop.time(), 0))
                except asyncio.CancelledError as exc:
                    if current is not None and current.cancelling() > 0:
                        cancellation = cancellation or exc
                        current.uncancel()
            logger.warning("Playwright startup did not finish within %.1fs; cancelled it", _PLAYWRIGHT_START_CLOSE_TIMEOUT_S)
        if not start.done() or start.cancelled():
            return None, cancellation
        try:
            return start.result(), cancellation
        except Exception:  # noqa: BLE001
            return None, cancellation

    async def close(self) -> None:
        from hearth_nb.browser.takeover import forget_takeover

        self._cancel_manual_idle_timer()
        self._manual_origin = self._manual_entry_url = ""
        if self.manual_control:
            forget_takeover(self)
        form_post, self._manual_form_post = self._manual_form_post, None
        cancellation: asyncio.CancelledError | None = None
        error: BaseException | None = None
        try:
            if form_post is not None:
                # Clear the one-use authorization before the context starts closing.
                with suppress(Exception):
                    await form_post.close()
        except asyncio.CancelledError as exc:
            cancellation = exc
        try:
            if self._context is not None:
                closing = asyncio.ensure_future(self._context.close())
                _, close_cancellation, error = await self._wait_despite_cancellation(closing)
                cancellation = cancellation or close_cancellation
        except asyncio.CancelledError as exc:
            cancellation = cancellation or exc
        except Exception as exc:  # noqa: BLE001
            error = exc
        finally:
            # HEA-331: stop the driver even if closing the context failed or was cancelled.
            if self._playwright is None and self._playwright_start is not None:
                # Cancelled during startup: wait (bounded) for the shielded start so the driver is stopped.
                self._playwright, start_cancellation = await self._startup_result_for_close(
                    self._playwright_start
                )
                cancellation = cancellation or start_cancellation
            if self._playwright is not None:
                stopping = asyncio.ensure_future(self._playwright.stop())
                _, stop_cancellation, stop_error = await self._wait_despite_cancellation(stopping)
                cancellation = cancellation or stop_cancellation
                if stop_error is not None:
                    # Do not swallow driver stop failures; cancellation still takes precedence.
                    logger.warning("Playwright driver stop failed (%s)", type(stop_error).__name__)
                    error = error or stop_error
            if self.signed_in_profile:
                self._profile_lock.close()
            else:
                remove_ephemeral_browser_profile_dir(self._profile_dir)
            self._profile_dir = None
            self._context = None
            self._browser = None
            self._playwright = None
            self._playwright_start = None
            self._page = None
            self.page = None
            self._named_document = None
            self._route_policy_installed = False
            self._popup_handler_installed = False
            self._primary_adopt_next_page = False
            self.manual_control = False
            self._page_cdp = None
            self._manual_activity_binding = self._manual_activity_script = self._handback_url = ""
        if cancellation is not None:
            raise cancellation
        if error is not None:
            if self.signed_in_profile:
                raise RuntimeError("Could not close the signed-in Hearth browser securely.") from None
            raise error


async def get_browser_backend(*, render: bool = False) -> BrowserBackend:
    if _TEST_BACKEND is not None:
        return _TEST_BACKEND
    # A page watch runs page scripts unattended, so it never gets the signed-in profile.
    from hearth_nb.browser.takeover import takeover_turn_active

    signed_in = nb_browser_signed_in_profile_enabled() and not render
    backend = PlaywrightBrowserBackend(signed_in=signed_in, takeover=takeover_turn_active())
    backend.render = render
    return backend


def set_browser_backend_for_tests(backend: BrowserBackend | None) -> None:
    global _TEST_BACKEND
    _TEST_BACKEND = backend


def reset_browser_backend_for_tests() -> None:
    set_browser_backend_for_tests(None)


async def ensure_browser_page(
    backend: BrowserBackend,
    *,
    tool: BrowserToolName,
    scope: BrowserHostScope,
    url: str | None,
) -> tuple[BrowserPageState | str, PageObservation]:
    requested_url = url if url is not None else (backend.page.url if backend.page else "")
    observation = PageObservation(tool, requested_url, None, "failed")
    committed = False
    navigating = False
    try:
        if url is None:
            page = backend.page
            if scope.actions_enabled and isinstance(backend, PlaywrightBrowserBackend):
                page = backend.current_page()
            state = page or "TOOL_ERROR: browser_open must run before other browser tools"
        elif not scope.may_open_url(url)[0]:
            # Revoke the document grant and keep the local edit binding in action turns.
            observation = replace(observation, outcome="refused", failure=scope.refusal_reason(url))
            scope.finish_open(success=False, preserve_page=scope.actions_enabled)
            return page_fetch_failed_tool_message(url), observation
        else:
            navigating = True
            scope.open_failure = ""
            followed = scope.followed_link_positions(url)
            state = await backend.open_url(url, tool=tool, scope=scope)
        if isinstance(state, BrowserPageState):
            if navigating:
                scope.note_page(state.url, (href for href, _ in state.links or ()), followed=followed)
            committed = True
            outcome: PageOutcome = "no_text"
            if state.text:
                # The tool still has to select and render the text for the model.
                visible = sanitize_document_text(browser_source_text(state.text)).strip()
                outcome = "not_shown" if visible_char_count(visible) else "filtered"
            observation = replace(observation, final_url=state.url, outcome=outcome)
        elif state == READ_ONLY_NAVIGATION_REFUSAL:
            observation = replace(observation, outcome="refused")
        elif state == PAGE_EMPTY_TOOL_ERROR:
            observation = replace(observation, outcome="no_text")
        elif state == PAGE_FILTERED_TOOL_ERROR:
            observation = replace(observation, outcome="filtered")
        elif navigating:
            observation = replace(observation, failure=scope.open_failure)
        return state, observation
    finally:
        # HEA-332: the calling tool records the one observation for this call, so the
        # acquisition observation is kept separately, not appended to the ledger.
        scope.page_acquisitions.append(observation)
        if navigating and not committed:
            scope.finish_open(success=False)
            backend.page = None
