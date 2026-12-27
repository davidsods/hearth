"""Bind a take-over POST to a native user submission in Chromium's isolated world."""

import json
from contextlib import suppress
from dataclasses import dataclass
from time import monotonic
from typing import Any
from uuid import uuid4


_INSTALL = r"""
(key => {
  if (window !== top || location.protocol !== 'https:' || !window.navigation) return;
  let input, activation, candidate, candidateTimeout, observed, proof;
  const publish = url => globalThis[key](JSON.stringify(url));
  const attr = (node, name) => Element.prototype.getAttribute.call(node, name);
  function target(form, button) {
    const explicit = (button && attr(button, 'formtarget')) ?? attr(form, 'target');
    // An explicitly empty target uses the first base target, just like an omitted one.
    return (explicit || document.querySelector('base[target]')?.getAttribute('target') || '_self').toLowerCase();
  }

  function isSubmitter(node) {
    return (node instanceof HTMLButtonElement || node instanceof HTMLInputElement) && node.type === 'submit';
  }
  function submitterInPath(event) {
    for (const node of event.composedPath()) {
      if (isSubmitter(node)) return node;
      if (node instanceof HTMLLabelElement && isSubmitter(node.control)) return node.control;
    }
    return null;
  }
  function recordInput(event, control, button) {
    input = activation = undefined;
    if (!event.isTrusted || !control?.form) return;
    const gesture = {event, form: control.form, button};
    input = gesture;
    setTimeout(() => {
      if (input === gesture) input = activation = undefined;
    }, 0);
  }
  addEventListener('pointerup', event => {
    const button = event.button === 0 ? submitterInPath(event) : null;
    recordInput(event, button, button);
  }, true);
  addEventListener('click', event => {
    // A label can forward a scripted click as a trusted click on its control.
    // Require matching physical input as well as the resulting trusted click.
    if (!event.isTrusted) {
      input = activation = undefined;
      return;
    }
    const button = event.composedPath().find(isSubmitter);
    if (event.button === 0 && button && input?.form === button.form &&
        (input.button === null || input.button === button) && !input.event.defaultPrevented) {
      activation = {event, form: button.form, button};
    }
  }, true);
  addEventListener('keydown', event => {
    const control = event.key === 'Enter' ? event.target : null;
    const button = isSubmitter(control) ? control : null;
    recordInput(event, button || (control instanceof HTMLInputElement ? control : null), button);
    if (input && !button) activation = input;  // Implicit submission can have no submitter.
  }, true);
  addEventListener('keyup', event => {
    if (event.key === ' ' && isSubmitter(event.target)) recordInput(event, event.target, event.target);
  }, true);

  addEventListener('submit', event => {
    if (!event.isTrusted || !(event.target instanceof HTMLFormElement)) return;
    const gesture = activation;
    input = activation = undefined;
    // Chromium can classify a scripted element.click() as user-initiated for navigation.
    // Require the native submit to follow a trusted activation of this form and submitter.
    if (!gesture || gesture.event.defaultPrevented || gesture.form !== event.target || gesture.button !== event.submitter) {
      candidate = candidate === undefined ? undefined : null;
      return;
    }
    // Two submit events before a native navigation make its form ambiguous.
    candidate = candidate === undefined ? event : null;
    navigation.removeEventListener('navigate', approveNative);
    setTimeout(() => {
      if (candidate === event) navigation.addEventListener('navigate', approveNative, {once: true});
    }, 0);
    clearTimeout(candidateTimeout);
    candidateTimeout = setTimeout(() => {
      candidate = undefined;
      navigation.removeEventListener('navigate', approveNative);
    }, 1000);
  }, true);

  function revoke() {
    if (proof) {
      proof = undefined;
      publish(null);
    }
  }

  navigation.addEventListener('navigate', event => {
    if (!event.isTrusted) return;
    observed = event;
    revoke();
  }, true);

  addEventListener('formdata', event => {
    // A form submission started inside a navigate listener can replace the
    // pending upload without firing its own navigate event in Chromium.
    if (event.isTrusted && observed?.eventPhase) {
      candidate = undefined;
      revoke();
    }
  }, true);

  function approveNative(event) {
    // Run after the site's existing navigate listeners so their cancellations stand.
    const submission = candidate;
    candidate = undefined;
    if (event !== observed || !event.isTrusted || !event.userInitiated || !event.formData ||
        !event.cancelable || event.defaultPrevented || event.signal.aborted || !submission) return;
    const {target: source, submitter} = submission;
    if (submission.defaultPrevented || source.getRootNode() !== document ||
        !['_self', '_top', '_parent'].includes(target(source, submitter))) return;
    const destination = new URL(event.destination.url);
    if (destination.origin !== location.origin || destination.username || destination.password) return;
    const action = (submitter && attr(submitter, 'formaction')) ?? attr(source, 'action');
    if (new URL(action || location.href, document.baseURI).href !== destination.href) return;
    const controls = Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, 'elements').get.call(source);
    if (Array.from(controls).some(control => control instanceof HTMLInputElement &&
        control.type === 'file' && attr(control, 'name') && !control.matches(':disabled'))) return;

    // Only publish navigation metadata. Chromium owns submission and serialization.
    proof = event;
    event.signal.addEventListener('abort', () => { if (proof === event) revoke(); }, {once: true});
    publish(destination.href);
  }
})(KEY)
"""


@dataclass
class _Submission:
    destination: str
    expires: float
    requested: bool = False
    request_id: str | None = None
    marked_url: str | None = None
    body_size: int = 0


class TakeoverFormPost:
    def __init__(self, cdp: Any) -> None:
        self._cdp = cdp
        self._key = uuid4().hex
        self._script = None
        self._frame_id = None
        self._context_id = None
        self._submission: _Submission | None = None
        self._listeners = {
            "Runtime.executionContextCreated": self._context_created,
            "Runtime.executionContextDestroyed": self._context_destroyed,
            "Runtime.bindingCalled": self._proof_published,
            "Page.frameRequestedNavigation": self._navigation_requested,
            "Network.requestWillBeSent": self._request_started,
            "Network.loadingFailed": self._request_failed,
            "Fetch.requestPaused": self._request_paused,
        }
        self._enabled: list[str] = []
        self._has_binding = False

    def _context_created(self, event: dict) -> None:
        context = event["context"]
        if context["name"] == self._key and context.get("auxData", {}).get("frameId") == self._frame_id:
            self._context_id = context["id"]
            self._submission = None

    def _context_destroyed(self, event: dict) -> None:
        if event["executionContextId"] == self._context_id:
            self._context_id = self._submission = None

    def _proof_published(self, event: dict) -> None:
        if event["name"] != self._key or event["executionContextId"] != self._context_id:
            return
        destination = json.loads(event["payload"])
        self._submission = _Submission(destination, monotonic() + 2) if destination else None

    def _navigation_requested(self, event: dict) -> None:
        if event["frameId"] != self._frame_id or not (submission := self._submission):
            return
        if (submission.requested or event["reason"] != "formSubmissionPost"
                or event["disposition"] != "currentTab" or event["url"] != submission.destination):
            self._submission = None
        else:
            submission.requested = True

    def _request_started(self, event: dict) -> None:
        if (event.get("frameId") != self._frame_id or event.get("type") != "Document"
                or not (submission := self._submission)):
            return
        request = event["request"]
        if (not submission.requested or submission.request_id or event.get("redirectResponse")
                or event["requestId"] != event["loaderId"] or not event.get("hasUserGesture")
                or request["method"] != "POST"
                or request["url"] + request.get("urlFragment", "") != submission.destination):
            self._submission = None
        else:
            submission.request_id = event["requestId"]

    def _request_failed(self, event: dict) -> None:
        if self._submission and self._submission.request_id == event["requestId"]:
            self._submission = None

    async def _request_paused(self, event: dict) -> None:
        request = event["request"]
        params = {"requestId": event["requestId"]}
        submission = self._submission
        if (submission and submission.request_id is not None and event.get("networkId") == submission.request_id
                and event["frameId"] == self._frame_id and event["resourceType"] == "Document"
                and request["method"] == "POST" and request["url"] == submission.destination.partition("#")[0]
                and not event.get("redirectedRequestId") and not submission.marked_url
                and monotonic() <= submission.expires):
            content_type = next((value for name, value in request["headers"].items()
                                 if name.lower() == "content-type"), "")
            entries = request.get("postDataEntries")
            if (content_type.split(";", 1)[0].lower() in
                    {"application/x-www-form-urlencoded", "text/plain", "multipart/form-data"}
                    and entries and all(entry.get("bytes") for entry in entries)):
                # CDP omits bytes for unsupported upload entries. Check the length
                # carried by Playwright without decoding the protocol's body data.
                submission.body_size = sum(len(entry["bytes"].rstrip("=")) * 3 // 4 for entry in entries)
                url = request["url"]
                separator = "&" if "?" in url else "?"
                submission.marked_url = params["url"] = f"{url}{separator}__hearth_post_{self._key}={uuid4().hex}"
            else:
                self._submission = None
        # Only CDP sees the marker. The URL override leaves the native upload untouched
        # and gives Playwright a one-use identifier for this precise paused request.
        try:
            await self._cdp.send("Fetch.continueRequest", params)
        except Exception:
            if self._submission is submission:
                self._submission = None
            with suppress(Exception):
                await self._cdp.send("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "Aborted"})

    async def install(self) -> None:
        for event, callback in self._listeners.items():
            self._cdp.on(event, callback)
        try:
            for domain, params in (("Page", {}), ("Runtime", {}), ("Network", {"maxPostDataSize": 0})):
                await self._cdp.send(f"{domain}.enable", params)
                self._enabled.append(domain)
            tree = await self._cdp.send("Page.getFrameTree")
            self._frame_id = tree["frameTree"]["frame"]["id"]
            await self._cdp.send("Runtime.addBinding", {"name": self._key, "executionContextName": self._key})
            self._has_binding = True
            result = await self._cdp.send("Page.addScriptToEvaluateOnNewDocument", {
                "worldName": self._key,
                "source": _INSTALL.replace("(KEY)", f"({json.dumps(self._key)})"),
            })
            self._script = result["identifier"]
            await self._cdp.send("Fetch.enable", {"patterns": [{"resourceType": "Document"}]})
            self._enabled.append("Fetch")
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        self._submission = None
        if self._script is not None:
            with suppress(Exception):
                await self._cdp.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": self._script})
            self._script = None
        if self._has_binding:
            with suppress(Exception):
                await self._cdp.send("Runtime.removeBinding", {"name": self._key})
            self._has_binding = False
        for domain in reversed(self._enabled):
            with suppress(Exception):
                await self._cdp.send(f"{domain}.disable")
        self._enabled.clear()
        for event, callback in self._listeners.items():
            self._cdp.remove_listener(event, callback)

    def consume(self, url: str, body_size: int) -> str | None:
        submission = self._submission
        if submission is None or submission.marked_url != url:
            return None
        self._submission = None
        if body_size == submission.body_size and monotonic() <= submission.expires:
            return submission.destination.partition("#")[0]
        return None
