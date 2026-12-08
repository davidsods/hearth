"""HEA-238: photo_eval resolves fixtures relative to the monorepo root."""

from __future__ import annotations

from pathlib import Path

from hearth_nb_dev.eval.photo_eval import _REPO_ROOT, resolve_photo_fixture_path

REPO = Path(__file__).resolve().parents[2]


def test_photo_eval_repo_root_contains_evals_dir() -> None:
    assert (_REPO_ROOT / "evals").is_dir()
    assert _REPO_ROOT.resolve() == REPO.resolve()


def test_he87_photo_path_resolves_to_existing_file() -> None:
    rel = "evals/fixtures/photos/receipt.png"
    path = resolve_photo_fixture_path(rel)
    assert path.is_file()
    assert path == (REPO / rel).resolve()