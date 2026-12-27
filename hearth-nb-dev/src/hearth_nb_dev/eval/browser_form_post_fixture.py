"""Exercise HEA-549's route and isolated-world admission boundary without a browser."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hearth_nb.browser.form_post import TakeoverFormPost
from hearth_nb.browser.route_policy import dispatch_takeover_route
from hearth_nb.flags import nb_browser_takeover_enabled


async def run_browser_form_post_fixture(steps: list[dict]) -> str:
    origin = "takeover.example"
    destination = f"https://{origin}/session"
    page = SimpleNamespace()
    page.main_frame = SimpleNamespace(page=page)
    child = SimpleNamespace(page=page)
    world = "disabled"
    listeners = {}
    marked_url = None

    def listen(event, callback):
        listeners[event] = callback

    async def cdp_send(method, params=None):
        nonlocal world, marked_url
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main"}}}
        if method == "Page.addScriptToEvaluateOnNewDocument":
            world = params["worldName"]
            listeners["Runtime.executionContextCreated"]({
                "context": {"name": world, "id": 1, "auxData": {"frameId": "main"}},
            })
            return {"identifier": "script"}
        if method == "Fetch.continueRequest":
            marked_url = params.get("url")
        else:
            assert method in {"Page.enable", "Runtime.enable", "Runtime.addBinding",
                              "Network.enable", "Fetch.enable"}
        return {}

    admission = TakeoverFormPost(SimpleNamespace(send=cdp_send, on=listen))
    enabled = nb_browser_takeover_enabled()
    if enabled:
        await admission.install()
    decisions = []
    for spec in steps:
        if enabled and spec.get("user_submission"):
            listeners["Runtime.bindingCalled"]({
                "name": world, "executionContextId": 1,
                "payload": json.dumps(destination),
            })
            if not spec.get("no_request"):
                listeners["Page.frameRequestedNavigation"]({
                    "frameId": "main", "reason": "formSubmissionPost", "disposition": "currentTab",
                    "url": destination,
                })
                post = {"method": "POST", "url": destination,
                        "headers": {"Content-Type": "application/x-www-form-urlencoded"},
                        "postDataEntries": [{"bytes": "Zml4dHVyZT0x"}]}
                listeners["Network.requestWillBeSent"]({
                    "type": "Document", "frameId": "main", "requestId": "nav", "loaderId": "nav",
                    "hasUserGesture": True, "request": post,
                })
                await listeners["Fetch.requestPaused"]({
                    "resourceType": "Document", "frameId": "main", "networkId": "nav", "requestId": "paused",
                    "request": post,
                })
        if spec.get("no_request"):
            continue
        method = spec.get("method", "POST")
        frame = child if spec.get("child_frame") else page.main_frame
        request = SimpleNamespace(
            url=marked_url if spec.get("marker") and marked_url else destination, method=method, frame=frame,
            post_data_buffer=b"fixture=1",
            resource_type=spec.get("resource_type", "document"), redirected_from=None,
            is_navigation_request=lambda: spec.get("resource_type", "document") == "document",
        )
        response = SimpleNamespace(status=200, headers={}, dispose=AsyncMock())
        route = SimpleNamespace(fetch=AsyncMock(return_value=response), fulfill=AsyncMock(), abort=AsyncMock())
        await dispatch_takeover_route(
            route, request, page=page, origin=origin, entry_url=destination if spec.get("entry") else "",
            active=lambda: not spec.get("inactive"), record_redirect=lambda *_: None,
            consume_form_post=admission.consume if enabled else None,
        )
        if route.fetch.await_count:
            assert not route.abort.await_count and route.fulfill.await_count == 1
            options = {"max_redirects": 0, "timeout": 25_000}
            if method == "POST":
                options["url"] = destination
            route.fetch.assert_awaited_once_with(**options)
            decisions.append(f"{spec['name']} forwarded")
        else:
            route.abort.assert_awaited_once_with("blockedbyclient")
            route.fulfill.assert_not_awaited()
            decisions.append(f"{spec['name']} blocked")
    return "\n".join(decisions)
