"""Fingerprint eval dataset + agent prompt + tool catalog for baseline gate."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from hearth_daemon.agent import SYSTEM_PROMPT_BASE
from hearth_daemon.tools.catalog import HEARTH_TOOL_CATALOG

from hearth_nb.eval._repo_root import find_repo_root

REPO_ROOT = find_repo_root()
V2_DATASET = REPO_ROOT / "evals" / "v2.yaml"
BASELINE_PATH = REPO_ROOT / "evals" / "baseline.json"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tool_catalog_canonical() -> bytes:
    rows = [
        {"name": e.name, "status": e.status, "notes": e.notes}
        for e in HEARTH_TOOL_CATALOG
    ]
    return json.dumps(rows, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_eval_content_hash(
    *,
    dataset_path: Path | None = None,
) -> str:
    """SHA-256 over v2 dataset bytes, system prompt, and tool catalog."""
    ds = dataset_path or V2_DATASET
    if not ds.is_file():
        raise FileNotFoundError(ds)
    dataset_digest = _sha256(ds.read_bytes())
    prompt_digest = _sha256(SYSTEM_PROMPT_BASE.encode("utf-8"))
    catalog_digest = _sha256(tool_catalog_canonical())
    combined = f"{dataset_digest}\n{prompt_digest}\n{catalog_digest}".encode()
    return _sha256(combined)