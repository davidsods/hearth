"""Guardrails for Hearth.xcodeproj/project.pbxproj (catches duplicate object IDs)."""

from __future__ import annotations

import re
from pathlib import Path

PBXPROJ = (
    Path(__file__).resolve().parents[1] / "HearthApp/Hearth.xcodeproj/project.pbxproj"
)


def _object_ids(text: str) -> list[str]:
    return re.findall(r"^\t\t(E[0-9A-F]{20,30}) ", text, flags=re.MULTILINE)


def _build_file_refs(text: str) -> list[str]:
    return re.findall(
        r"PBXBuildFile; fileRef = (E[0-9A-F]{20,30})",
        text,
    )


def test_pbxproj_unique_object_ids():
    body = PBXPROJ.read_text(encoding="utf-8")
    ids = _object_ids(body)
    assert ids, "expected object IDs in pbxproj"
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    assert not dupes, f"duplicate PBX object IDs: {dupes}"


def test_pbxproj_build_files_reference_known_objects():
    body = PBXPROJ.read_text(encoding="utf-8")
    known = set(_object_ids(body))
    for ref in _build_file_refs(body):
        assert ref in known, f"PBXBuildFile fileRef {ref} missing PBXFileReference"


def test_pbxproj_root_main_group_not_reused_as_build_file():
    body = PBXPROJ.read_text(encoding="utf-8")
    root_id = "E10000000000000000000030"
    assert re.search(
        rf"^{re.escape(root_id)} /\* TelegramTokenStore",
        body,
        flags=re.MULTILINE,
    ) is None, "root mainGroup ID must not alias a PBXBuildFile"


def test_pbxproj_parseable_openstep_shape():
    """Cheap sanity: braces balanced and rootObject present."""
    body = PBXPROJ.read_text(encoding="utf-8")
    assert body.startswith("// !$*UTF8*$!")
    assert body.count("{") == body.count("}")
    assert "rootObject = E10000000000000000000050" in body