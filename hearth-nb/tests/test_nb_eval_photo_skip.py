"""HEA-87 eval skip when ocrmac is absent."""

from __future__ import annotations

import pytest

# hearth-nb CI job runs without src/ on PYTHONPATH; the legacy runner only exists in the full tree.
runner = pytest.importorskip("hearth_daemon.eval.runner")

from hearth_nb_dev.eval.__main__ import install_photo_ocrmac_eval_skip  # noqa: E402


def test_requires_ocrmac_skips_when_backend_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    install_photo_ocrmac_eval_skip()
    monkeypatch.setattr("hearth_nb.photos.ocr.resolve_photo_ocr_backend", lambda: None)
    skip, reason = runner.expected_skip_from_metadata(
        {
            "requires_ocrmac": True,
            "expected_skip_reason": "requires_ocrmac (Mac + ocrmac only)",
        }
    )
    assert skip is True
    assert "ocrmac" in reason.lower()