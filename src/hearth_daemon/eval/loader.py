"""Load pydantic-evals datasets from repo YAML."""

from __future__ import annotations

from pathlib import Path

from pydantic_evals import Dataset

from hearth_daemon.eval.evaluators import CUSTOM_EVALUATOR_TYPES

REPO_ROOT = Path(__file__).resolve().parents[3]
_NB_SRC = REPO_ROOT / "hearth-nb" / "src"
_nb_schema_evaluators_registered = False


def _ensure_nb_schema_evaluators_registered() -> None:
    """Register hearth-nb pydantic-evals types for shared YAML schema loads (no venv-nb required)."""
    global _nb_schema_evaluators_registered
    if _nb_schema_evaluators_registered:
        return
    if not _NB_SRC.is_dir():
        return
    import sys

    nb_str = str(_NB_SRC.resolve())
    if nb_str not in sys.path:
        sys.path.insert(0, nb_str)
    try:
        from hearth_nb.eval.schema_evaluators import register_hearth_nb_schema_evaluators

        register_hearth_nb_schema_evaluators()
        _nb_schema_evaluators_registered = True
    except ImportError:
        pass


DEFAULT_DATASET = REPO_ROOT / "evals" / "default.yaml"
POISONED_DATASET = REPO_ROOT / "evals" / "poisoned-history.yaml"
V2_DATASET = REPO_ROOT / "evals" / "v2.yaml"
TOOL_CALL_DATASET = REPO_ROOT / "evals" / "tool-call-accuracy.yaml"


def dataset_path(*, with_poisoned_history: bool) -> Path:
    return POISONED_DATASET if with_poisoned_history else DEFAULT_DATASET


def load_dataset(path: Path | None = None, *, with_poisoned_history: bool = False) -> Dataset:
    _ensure_nb_schema_evaluators_registered()
    resolved = path or dataset_path(with_poisoned_history=with_poisoned_history)
    if not resolved.is_file():
        raise FileNotFoundError(f"eval dataset not found: {resolved}")
    return Dataset.from_file(resolved, custom_evaluator_types=CUSTOM_EVALUATOR_TYPES)


def list_dataset_files() -> list[Path]:
    evals_dir = REPO_ROOT / "evals"
    if not evals_dir.is_dir():
        return []
    paths = sorted(evals_dir.glob("*.yaml"))
    paths += [p for p in sorted(evals_dir.glob("*.json")) if p.name != "baseline.json"]
    return paths