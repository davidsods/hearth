"""Parse HEA-289's synthetic action fixtures without the eval harness."""

from dataclasses import replace
from typing import Any

from pydantic import TypeAdapter

from hearth_nb.browser.actions import BrowserActionSnapshot, ElementSnapshot


def action_fixture_snapshot(
    element: dict[str, Any] | None, *, inert_document: bool,
) -> BrowserActionSnapshot:
    url = "https://actions.example/"
    elements = ()
    if element:
        parsed = TypeAdapter(ElementSnapshot).validate_python(element)
        href = dict(parsed.attrs).get("href", "")
        elements = (parsed,)
        if parsed.tag == "a" and inert_document and href.startswith("#"):
            # The flat fixture represents a document with a heading at its fragment target.
            elements = (replace(parsed, navigation_url=url + href), ElementSnapshot(href, "h2"))
    return BrowserActionSnapshot(url, "eval", elements, inert_document, document_id="fixture")
